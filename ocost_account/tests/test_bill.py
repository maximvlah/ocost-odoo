from typing import Any

from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.models.file import OcostFile
from odoo.addons.ocost.tests.common import TOKEN, OcostCase, pdf

SURE = {"confidence": "checked"}
INVOICE: dict[str, Any] = {
    "kind": "invoice",
    "direction": "incoming",
    "number": "R-20884",
    "issue_date": "2026-11-12",
    "due_date": "2026-12-12",
    "currency": "EUR",
    "seller": {"name": "Baustoff Keller GmbH", "vat_id": "DE 111111117"},
    "totals": {"gross": 1515},
    "sources": {
        "number": SURE,
        "issue_date": SURE,
        "due_date": SURE,
        "seller.vat_id": SURE,
    },
}


@tagged("post_install", "-at_install")
class TestBill(OcostCase, AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.keller = cls.env["res.partner"].create(
            {"name": "Baustoff Keller GmbH", "vat": "DE111111117", "is_company": True}
        )

    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        # The accounting tests' own company, connected alone.
        cls.company = cls.company_data["company"]
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.transaction.invalidate_ormcache()
        return res

    def arrive(self, name="R-20884.pdf", content=None, **document):
        self.ocost.upload(name, content or pdf(name), **{**INVOICE, **document})
        self.run_job("fetch")
        line = self.env["ocost.file"].search(
            [("direction", "=", "in"), ("name", "=", name)]
        )
        self.run_job()
        return line, self.env[line.res_model].browse(line.res_id)

    def test_an_invoice_is_a_draft_bill_with_its_file(self):
        line, move = self.arrive()
        self.assertEqual(move._name, "account.move")
        self.assertEqual((move.move_type, move.state), ("in_invoice", "draft"))
        self.assertEqual(move.partner_id, self.keller)
        self.assertEqual(move.ref, "R-20884")
        self.assertEqual(str(move.invoice_date), "2026-11-12")
        self.assertEqual(str(move.invoice_date_due), "2026-12-12")
        self.assertEqual(move.message_main_attachment_id.id, line.attachment)
        self.assertEqual(move.company_id, self.company)
        said = " ".join(move.message_ids.mapped("body"))
        self.assertIn("Baustoff Keller GmbH", said)
        [file] = self.ocost.files.values()
        record = file["records"][self.ocost.tokens[TOKEN]["id"]][0]
        self.assertEqual(record["kind"], "bill", "Ocost learns where it went")
        self.assertFalse(self.sent(), "and never gets it back")

    def test_what_is_in_doubt_stays_empty(self):
        doubt = {"confidence": "doubt"}
        _line, move = self.arrive(
            sources={"number": doubt, "issue_date": doubt, "due_date": doubt}
        )
        self.assertFalse(move.ref or move.invoice_date or move.partner_id)
        self.assertEqual(move.state, "draft")

    def test_its_currency(self):
        """Ocost lists no source for it; the company's would be a guess."""
        chf = self.env.ref("base.CHF")
        chf.active = True
        _line, move = self.arrive(currency="CHF")
        self.assertEqual(move.currency_id, chf)
        self.env.ref("base.JPY").active = False
        _line, move = self.arrive("Yen.pdf", currency="JPY", number="Y-1")
        self.assertEqual(move.currency_id, self.company.currency_id)
        self.assertIn("JPY", " ".join(move.message_ids.mapped("body")))

    def test_never_a_partner_by_name_alone(self):
        _line, move = self.arrive(seller={"name": "Baustoff Keller GmbH"})
        self.assertFalse(move.partner_id)

    def test_a_partner_by_the_account(self):
        bank = {
            "account_number": "DE89370400440532013000",
            "partner_id": self.keller.id,
        }
        self.env["res.partner.bank"].create(bank)
        sources = {"payment.iban": SURE}
        payment = {"iban": "DE89370400440532013000"}
        _line, move = self.arrive(seller={}, payment=payment, sources=sources)
        self.assertEqual(move.partner_id, self.keller)
        payment["assigned_to"] = {"name": "Factor AG"}
        _line, move = self.arrive("F.pdf", seller={}, payment=payment, sources=sources)
        self.assertFalse(move.partner_id, "a factor's account isn't the seller's")

    def test_an_invoice_read_next_month_becomes_a_bill_then(self):
        """Past the plan it is stored, closed; read, it is what it always was."""
        unread = {"id": None, "name": "Unread", "kind": "unread"}
        file_id = self.ocost.upload("Late.pdf", pdf("late"), folders=[unread])
        file = self.ocost.files[file_id]
        file.update(status="not_read", reason="limit")
        self.run_job("fetch")
        self.run_job()
        row = self.env["ocost.file"].sudo().search([("ocost_id", "=", file_id)])
        stored = row.attachment
        self.assertEqual(row.folder_id.kind, "unread")
        self.assertFalse(row._on_record())
        self.ocost.documents[file["sha256"]] = INVOICE
        self.ocost.change(file_id, "file.read", status="read", reason=None)
        self.run_job("fetch")
        self.run_job()
        self.ocost.change(file_id, folders=[])
        self.run_job("fetch")
        self.run_job()
        self.assertEqual(row.res_model, "account.move")
        move = self.env["account.move"].browse(row.res_id)
        self.assertEqual((move.state, move.ref), ("draft", INVOICE["number"]))
        self.assertFalse(self.env["ir.attachment"].browse(stored).exists())
        self.assertEqual(self.ocost.files[file_id]["name"], "Late.pdf")

    def test_a_bill_somebody_made_gets_the_file(self):
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": self.keller.id,
                "ref": "R-20884",
                "invoice_date": "2026-11-12",
            }
        )
        _line, move = self.arrive()
        self.assertEqual(move, bill)
        _line, move = self.arrive("Next year.pdf", issue_date="2027-01-12")
        self.assertNotEqual(move, bill, "numbers start again each year")

    def test_a_projects_invoice_is_a_bill_and_in_its_folder(self):
        """One file, seen from both."""
        tower = {"id": "f-1", "name": "Tower B", "kind": "project"}
        line, move = self.arrive(folders=[tower])
        self.assertEqual((move._name, move.state), ("account.move", "draft"))
        self.assertEqual(line.folder_id.name, "Tower B")
        files = self.env["ir.attachment"].search([("name", "=", "R-20884.pdf")])
        self.assertEqual(len(files), 1)
        if "documents.document" in self.env:
            [seen] = line.sudo().folder_id.document_id.children_ids
            target = seen.shortcut_document_id or seen
            self.assertEqual(target.attachment_id, files)
        said = self.ocost.files[line.ocost_id]["said"]
        self.assertEqual([f["name"] for f in said["folders"]], ["Tower B"])

    def test_the_books_facts_go_to_ocost(self):
        line, move = self.arrive(totals={})
        [record] = self.ocost.files[line.ocost_id]["said"]["records"]
        self.assertNotIn("gross", record["facts"], "no lines, no amounts")
        move.invoice_line_ids = [
            (0, 0, {"name": "Cement", "price_unit": 100, "tax_ids": False})
        ]
        self.run_job()
        [record] = self.ocost.files[line.ocost_id]["said"]["records"]
        self.assertEqual(record["facts"]["state"], "draft")
        self.assertIsNone(record["facts"]["number"])
        self.assertEqual(record["facts"]["gross"], "100.00")
        move.action_post()
        self.run_job()
        [record] = self.ocost.files[line.ocost_id]["said"]["records"]
        facts = record["facts"]
        self.assertEqual((facts["state"], facts["number"]), ("posted", move.name))
        self.assertEqual((facts["gross"], facts["paid"]), ("100.00", "no"))

    def test_a_credit_note(self):
        _line, move = self.arrive(kind="credit_note")
        self.assertEqual(move.move_type, "in_refund")

    def without_expenses_app(self):
        """As where Odoo has no app for expenses: `ocost_expense` isn't there."""
        self.patch(
            type(self.env["ocost.file"]),
            "_expenses",
            lambda rows, found: OcostFile._expenses(rows, found),
        )

    def spent(self, **one):
        """What somebody paid with their own money."""
        return {
            "document_id": "d-1",
            "state": "approved",
            "person": {"id": "p-1", "name": "Mira Sommerfeld", "email": None},
            "approved_by": "Jana Fischer",
            "approved_at": "2026-11-14T09:00:00Z",
            "supplier": "Baustoff Keller GmbH",
            "gross": 1515,
            "owed": 1515,
            "currency": "EUR",
            **one,
        }

    def test_what_somebody_paid_themselves_is_no_bill(self):
        self.without_expenses_app()
        file_id = self.ocost.upload("Own.pdf", pdf("own"), **INVOICE)
        self.ocost.expenses[file_id] = [self.spent()]
        self.run_job("fetch")
        self.run_job()
        row = self.env["ocost.file"].search([("ocost_id", "=", file_id)])
        self.assertNotEqual(row.res_model, "account.move")
        self.assertTrue(row.aside)
        for name in ("Mira Sommerfeld", "Jana Fischer"):
            self.assertIn(name, row.reason)
        if "documents.document" in self.env:
            document = self.env[row.res_model].sudo().browse(row.res_id)
            said = " ".join(document.message_ids.mapped("body"))
            self.assertIn("Mira Sommerfeld", said)

    def test_a_draft_bill_goes_when_somebody_paid_it(self):
        self.without_expenses_app()
        line, move = self.arrive()
        self.ocost.spend(line.ocost_id, self.spent())
        self.run_job("fetch")
        self.run_job()
        self.assertFalse(move.exists())
        self.assertIn("Mira Sommerfeld", line.reason)
        self.ocost.spend(line.ocost_id)
        for job in ("fetch", "send", "fetch", "send"):
            self.run_job(job)
        self.assertEqual(line.res_model, "account.move", "nobody's: a bill after all")

    def test_a_draft_with_amounts_goes_unless_a_line_was_changed(self):
        self.without_expenses_app()
        currency = self.company.currency_id.name
        line, move = self.arrive(currency=currency)
        self.assertEqual(move.amount_total, 1515)
        self.ocost.spend(line.ocost_id, self.spent())
        self.run_job("fetch")
        self.run_job()
        self.assertFalse(move.exists())
        line, move = self.arrive("Two.pdf", number="R-2", currency=currency)
        changed = move.invoice_line_ids
        changed.name = "Cement"
        self.env.flush_all()
        # One test is one transaction, whose times are all the same.
        self.env.cr.execute(
            "UPDATE account_move_line SET write_date = write_date + interval '1s'"
            " WHERE id = %s",
            [changed.id],
        )
        self.env.invalidate_all()
        self.ocost.spend(line.ocost_id, self.spent())
        self.run_job("fetch")
        self.run_job()
        self.assertTrue(move.exists(), "somebody works on it")

    def test_a_bill_in_the_books_stays_and_says_who_paid(self):
        self.without_expenses_app()
        line, move = self.arrive()
        move.invoice_line_ids = [
            (0, 0, {"name": "Cement", "price_unit": 100, "tax_ids": False})
        ]
        move.action_post()
        self.ocost.spend(line.ocost_id, self.spent())
        self.run_job("fetch")
        self.run_job()
        self.assertEqual(move.state, "posted")
        self.assertIn("Mira Sommerfeld", " ".join(move.message_ids.mapped("body")))

    def test_our_own_invoice_is_no_bill(self):
        line, _record = self.arrive(direction="outgoing")
        self.assertNotEqual(line.res_model, "account.move")

    def test_a_file_on_a_bill_says_which(self):
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": self.keller.id,
                "invoice_date": "2026-11-12",
                "invoice_line_ids": [(0, 0, {"name": "Cement", "price_unit": 8.4})],
            }
        )
        self.attach(bill)
        self.run_job()
        bill.action_post()
        self.run_job()
        [file] = self.ocost.files.values()
        [[record]] = file["records"].values()
        self.assertEqual(record["kind"], "bill")
        self.assertTrue(record["name"].startswith(bill.name), "its number, once posted")
        self.assertEqual(record["partner"]["vat_id"], "DE111111117")

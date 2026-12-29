from typing import Any
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.tests.common import OcostCase, pdf

SURE = {"confidence": "checked"}
INVOICE: dict[str, Any] = {
    "kind": "invoice",
    "direction": "incoming",
    "number": "R-20884",
    "issue_date": "2026-11-12",
    "due_date": "2026-12-12",
    "seller": {"name": "Baustoff Keller GmbH", "vat_id": "DE 111111117"},
    "totals": {"net": 100, "tax": 19, "gross": 119},
    "vat_breakdown": [
        {"category": "S", "rate": 19, "taxable_amount": 100, "tax_amount": 19}
    ],
    "sources": {
        "number": SURE,
        "issue_date": SURE,
        "due_date": SURE,
        "seller.vat_id": SURE,
    },
}


class WithPayments:
    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        cls.company = cls.company_data["company"]
        cls.env.user.groups_id += cls.env.ref("documents.group_documents_system")
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.registry.clear_cache()
        cls.vat = cls.company.account_purchase_tax_id = cls.env["account.tax"].create(
            {
                "name": "19%",
                "amount": 19,
                "type_tax_use": "purchase",
                "company_id": cls.company.id,
            }
        )
        return res

    def arrive(self, name="R-20884.pdf", old=True, **document):
        """A document that was in Ocost before connecting: in a folder, no bill."""
        said = {**INVOICE, "currency": self.company.currency_id.name, **document}
        file_id = self.ocost.upload(name, pdf(name), **said)
        Rows = self.env["ocost.file"]
        with patch.object(type(Rows), "_bring_all"):
            self.run_job("fetch")
        row = Rows.search([("ocost_id", "=", file_id)])
        row.old = old
        self.run_job("fetch")
        self.run_job()
        return row

    def pay(
        self, amount=-119.0, ref="BAUSTOFF KELLER BERLIN", day="2026-11-14", **vals
    ):
        return self.env["account.bank.statement.line"].create(
            {
                "journal_id": self.company_data["default_journal_bank"].id,
                "amount": amount,
                "payment_ref": ref,
                "date": day,
                **vals,
            }
        )

    def settle(self, line, *rows):
        """What a person does then: posts the drafts, and validates what Ocost
        put into Odoo's own form of the payment."""
        ids = line.ocost_book([r.attachment for r in rows], checked=True)["ids"]
        moves = self.env["account.move"].browse(ids)
        for move in moves.filtered(lambda m: m.state == "draft"):
            move.partner_id = move.partner_id or self.partner_a
            move.action_post()
        # Beside its bill the file is another attachment.
        ids = [r.attachment for r in rows]
        lines = line.ocost_book(ids, checked=True)["lines"]
        form = self.env["bank.rec.widget"].with_context(default_st_line_id=line.id)
        form = form.new({})
        form._action_add_new_amls(self.env["account.move.line"].browse(lines))
        form._action_validate()
        return moves


@tagged("post_install", "-at_install")
class TestBank(WithPayments, OcostCase, AccountTestInvoicingCommon):
    def told(self, line):
        return line.ocost_documents()[line.id]

    def book(self, line, at=0):
        document = self.told(line)["documents"][at]["id"]
        return self.env["account.move"].browse(line.ocost_book(document)["ids"])

    def checks(self, line, row):
        return {
            c["name"]: c["fits"] for c in line.ocost_compare(row.attachment)["checks"]
        }

    def test_a_payment_becomes_a_draft_bill(self):
        keller = self.env["res.partner"].create(
            {"name": "Keller", "vat": "DE111111117", "is_company": True}
        )
        row, line = self.arrive(), self.pay()
        self.assertNotEqual(row.res_model, "account.move")
        told = self.told(line)
        self.assertTrue(told["sure"])
        self.assertIs(told["documents"][0]["bill"], False)
        move = self.book(line)
        self.assertEqual((move.move_type, move.state), ("in_invoice", "draft"))
        self.assertEqual((move.ref, move.amount_total), ("R-20884", 119))
        self.assertEqual(move.invoice_line_ids.tax_ids, self.vat)
        self.assertEqual(move.partner_id, keller)
        self.assertFalse(line.is_reconciled, "Odoo 18 matches no drafts")
        self.assertEqual(self.told(line)["documents"][0]["bill"], "draft")
        self.assertEqual((row.res_model, row.res_id), (move._name, move.id))
        self.assertEqual(move.message_main_attachment_id.id, row.attachment)
        self.assertEqual(len(move.attachment_ids), 1)
        if "extract_state" in move:
            self.assertEqual(move.extract_state, "no_extract_requested")
        self.assertEqual(self.settle(line, row), move)
        self.assertTrue(line.is_reconciled)
        self.assertEqual(line.partner_id, keller)
        self.assertIn(move, line.line_ids._all_reconciled_lines().move_id)
        self.assertEqual(self.pay().ocost_documents().popitem()[1]["documents"], [])

    def test_the_draft_that_came_by_itself(self):
        """An invoice sent after connecting is a draft without an amount."""
        row = self.arrive(old=False)
        self.assertEqual(row.res_model, "account.move")
        line = self.pay()
        self.assertEqual(self.told(line)["documents"][0]["bill"], "draft")
        self.assertEqual(line.ocost_compare(row.attachment)["bill"], "draft")
        move = self.book(line)
        self.assertEqual((move.id, move.amount_total), (row.res_id, 119))
        self.assertEqual(move.state, "draft")
        move.partner_id = self.partner_a
        move.action_post()
        self.assertEqual(self.told(line)["documents"][0]["bill"], "posted")
        self.settle(line, row)
        self.assertTrue(line.is_reconciled)

    def test_the_same_amount_every_month(self):
        for number, day in {"H-1": "2026-10-12", "H-2": "2026-11-12"}.items():
            self.arrive(f"{number}.pdf", number=f"{number}000", issue_date=day)
        told = self.told(self.pay())
        self.assertTrue(told["sure"])
        self.assertIn("H-2000", told["documents"][0]["line"])
        told = self.told(self.pay(ref="Keller H-1000", day="2026-11-14"))
        self.assertIn("H-1000", told["documents"][0]["line"], "its number decides")
        told = self.told(self.pay(day="2026-11-24"))
        self.assertFalse(told["sure"])
        self.assertEqual(len(told["documents"]), 2, "a person chooses")

    def test_what_does_not_fit(self):
        self.arrive()
        self.assertFalse(self.told(self.pay(-119.01))["documents"])
        self.assertFalse(self.told(self.pay(119.0))["documents"], "came in")
        self.assertFalse(self.told(self.pay(day="2026-10-20"))["documents"], "before")
        told = self.told(self.pay(ref="Somebody else"))
        self.assertFalse(told["sure"], "the amount alone")
        self.assertEqual(len(told["documents"]), 1)

    def test_a_name_as_banks_write_it(self):
        for said, seller, same in (
            ("DHL PAKET 4711", "DHL GmbH", True),
            ("HETZNERONLINE", "Hetzner Online GmbH", True),
            ("BAHN DEUTSCHE", "Deutsche Post AG", False),
            ("Miete", None, False),
            ("Miete", "ALS KG", False),
        ):
            line = self.pay(ref=said)
            self.assertIs(line._ocost_names(seller), same, seller)

    def test_beside_each_other(self):
        row = self.arrive()
        line = self.pay()
        fits = {"Amount": "exact", "Date": "fits", "Payee": "fits"}
        self.assertEqual(self.checks(line, row), fits)
        line = self.pay(ref="Rechnung R 20884", day="2026-11-12")
        fits = {"Amount": "exact", "Number": "exact", "Date": "exact", "Payee": "off"}
        self.assertEqual(self.checks(line, row), fits)
        line = self.pay(-120.0, "Baustoff Keller GmbH", "2026-11-02")
        fits = {"Amount": "off", "Date": "off", "Payee": "exact"}
        self.assertEqual(self.checks(line, row), fits)

    def test_the_payment_names_another_number(self):
        """The same amount to the same supplier, and still not this one."""
        row = self.arrive()
        line = self.pay(ref="BAUSTOFF KELLER Rechnung Nr. R-20999 vom 12.11.2026")
        told = self.told(line)
        self.assertFalse(told["sure"])
        self.assertIn("R-20999", told["said"])
        self.assertEqual(self.checks(line, row)["Number"], "off")
        line = self.pay(ref="BAUSTOFF KELLER Rechnung vom 12.11.2026")
        self.assertTrue(self.told(line)["sure"], "a day is no number")
        line = self.pay(ref="RNR 20884")
        self.assertTrue(self.told(line)["sure"], "without its letters")

    def test_paid_into_another_account(self):
        """Bank details changed on the way: a person sees it before it is
        booked, however well the rest fits."""
        row = self.arrive(payment={"iban": "DE89 3704 0044 0532 0130 00"})
        line = self.pay(account_number="DE89370400440532013000")
        self.assertEqual(self.checks(line, row)["Account"], "exact")
        line = self.pay(account_number="DE02120300000000202051")
        self.assertEqual(self.checks(line, row)["Account"], "off")
        told = line.ocost_book(row.attachment)
        self.assertIn("off", [c["fits"] for c in told["checks"]])
        self.assertNotIn("ids", told)
        self.assertTrue(line.ocost_book(row.attachment, checked=True)["ids"])

    def test_less_the_discount(self):
        discount = {"percent": 2, "days": 10, "due_date": "2026-11-22"}
        row = self.arrive(early_payment_discounts=[discount])
        line = self.pay(-116.62)
        self.assertEqual(self.checks(line, row)["Amount"], "fits")
        late = self.pay(-116.62, day="2026-11-23")
        self.assertEqual(self.checks(late, row)["Amount"], "off")

    def test_several_bills_with_one_payment(self):
        """Two bills less a credit note, all on the one payment."""
        first = self.arrive()
        second = self.arrive("R-20885.pdf", number="R-20885")
        back = self.arrive("G-1.pdf", number="G-1000", kind="credit_note")
        line, rows = self.pay(), (first, second, back)
        ids = [r.attachment for r in rows]
        told = line.ocost_compare(ids)
        self.assertEqual(told["checks"][0]["fits"], "exact", told["checks"])
        self.assertFalse(told["bill"])
        booked = line.ocost_book(ids)
        moves = self.env["account.move"].browse(booked["ids"])
        self.assertEqual(set(moves.mapped("state")), {"draft"})
        self.assertFalse(booked["lines"])
        moves[0].partner_id = self.partner_a
        moves[0].action_post()
        ids = [r.attachment for r in rows]
        self.assertFalse(line.ocost_book(ids)["lines"], "all of them or none")
        self.assertEqual(self.settle(line, *rows), moves)
        self.assertEqual(len(moves), 3)
        self.assertTrue(line.is_reconciled)
        self.assertEqual(
            line.line_ids._all_reconciled_lines().move_id - line.move_id, moves
        )
        with self.assertRaises(UserError):
            self.pay().ocost_compare([back.attachment])

    def test_another_payment_for_a_document(self):
        row = self.arrive()
        line, rent = self.pay(-20.0, "Coffee"), self.pay(-900.0, "Rent November")
        keller = self.pay()
        found = line.ocost_payments(attachment_ids=[row.attachment])
        self.assertEqual(found[0]["id"], keller.id, "its amount first")
        self.assertIn(rent.id, [x["id"] for x in found])
        self.assertEqual([x["id"] for x in line.ocost_payments("rent")], [rent.id])
        self.assertEqual([x["id"] for x in line.ocost_payments("900,00")], [rent.id])
        self.settle(keller, row)
        self.assertNotIn(keller.id, [x["id"] for x in line.ocost_payments()])

    def test_the_payment_of_chosen_documents(self):
        """From the search page: no payment yet, but the documents."""
        rows = self.arrive() + self.arrive(
            "B.pdf", number="B", totals={"gross": 30.1}, vat_breakdown=[]
        )
        self.pay(-20.0, "Coffee")
        both, back = self.pay(-149.1), self.pay(119.0, "Back")
        nobody = self.env["account.bank.statement.line"]
        found = nobody.ocost_payments(attachment_ids=rows.mapped("attachment"))
        self.assertEqual([x["id"] for x in found if x["same"]], [both.id])
        self.assertEqual(found[0]["id"], both.id)
        self.assertNotIn(back.id, [x["id"] for x in found], "money that came in")
        credit = self.arrive("C.pdf", kind="credit_note", number="C")
        found = nobody.ocost_payments(attachment_ids=[credit.attachment])
        self.assertEqual([x["id"] for x in found if x["same"]], [back.id])
        contract = self.arrive("D.pdf", kind="contract")
        with self.assertRaises(UserError):
            nobody.ocost_payments(attachment_ids=[contract.attachment])
        pays = self.env["ocost.connection"].search_info()["pays"]
        self.assertIn("invoice", pays)
        clerk = new_test_user(self.env, "clerk", groups="base.group_user")
        search = self.env["ocost.connection"].with_user(clerk)
        self.assertFalse(search.search_info()["pays"])

    def test_a_document_looked_for(self):
        """Those of the payment's amount come first, contracts not at all."""
        for name, gross, said in (
            ("A.pdf", 20, {}),
            ("B.pdf", 119, {}),
            ("C.pdf", 119, {"kind": "contract"}),
        ):
            row = self.arrive(name, totals={"gross": gross}, number=name, **said)
            self.ocost.pages[row.sha256] = ["scaffolding"]
        found = self.pay().ocost_look("scaffolding")
        self.assertEqual(
            [(d["name"], d["same"]) for d in found], [("B.pdf", True), ("A.pdf", False)]
        )

    def test_who_takes_it_itself(self):
        """A direct debit goes into an account no invoice prints."""
        row = self.arrive(payment={"iban": "DE89370400440532013000"})
        line = self.pay(
            ref="SEPA-Lastschrift Baustoff Keller",
            account_number="DE02120300000000202051",
        )
        self.assertNotIn("Account", self.checks(line, row))

    def test_only_a_bill_of_a_supplier(self):
        line = self.pay()
        for name, said in {
            "Contract.pdf": {"kind": "contract"},
            "Ours.pdf": {"direction": "outgoing"},
        }.items():
            row = self.arrive(name, **said)
            with self.assertRaises(UserError):
                line.ocost_book(row.attachment, checked=True)
        row = self.arrive()
        self.settle(line, row)
        with self.assertRaises(UserError):
            self.pay().ocost_book(row.attachment, checked=True)

    def test_not_what_an_expense_or_a_closed_folder_has(self):
        row, line = self.arrive(), self.pay()
        row.expense = "yes"
        self.assertFalse(self.told(line)["documents"])
        row.expense = False
        row.folder_id.kind = "private"
        self.assertFalse(self.told(line)["documents"])

    def test_only_what_the_person_may_open(self):
        """Who keeps the books, and may not into the documents' folder."""
        self.arrive()
        line = self.pay()
        document = self.told(line)["documents"][0]["id"]
        user = new_test_user(
            self.env,
            "books",
            groups="account.group_account_user",
            company_id=self.company.id,
            company_ids=[(6, 0, self.company.ids)],
        )
        line = line.with_user(user)
        self.assertFalse(line.ocost_documents()[line.id]["documents"])
        with self.assertRaises(UserError):
            line.ocost_book(document)
        user.groups_id += self.env.ref("documents.group_documents_system")
        move = self.env["account.move"].browse(line.ocost_book(document)["ids"])
        self.assertEqual(move.create_uid, user)

    def test_a_tax_nobody_can_say(self):
        """Then the sum is right, and the bill says what is missing."""
        groups = [{"category": "S", "rate": 7, "taxable_amount": 111.21}]
        self.arrive(vat_breakdown=groups)
        move = self.book(self.pay())
        self.assertEqual(move.amount_total, 119)
        self.assertFalse(move.invoice_line_ids.tax_ids)
        self.assertIn("check the tax", " ".join(move.message_ids.mapped("body")))

    def test_the_suppliers_own_rounding(self):
        groups = [{"category": "S", "rate": 19, "taxable_amount": 100.01}]
        self.arrive(vat_breakdown=groups, totals={"gross": 119.02})
        line = self.pay(-119.02)
        move = self.book(line)
        self.assertEqual((move.amount_untaxed, move.amount_total), (100.01, 119.02))
        self.assertEqual(move.invoice_line_ids.tax_ids, self.vat)

    def test_a_credit_note(self):
        row = self.arrive(kind="credit_note")
        line = self.pay(119.0)
        move = self.settle(line, row)
        self.assertEqual((move.move_type, move.amount_total), ("in_refund", 119))
        self.assertTrue(line.is_reconciled)

    def test_one_that_is_paid_already(self):
        """Typed by somebody and paid: no second bill."""
        self.env["res.partner"].create(
            {"name": "Keller", "vat": "DE111111117", "is_company": True}
        )
        row = self.arrive()
        self.settle(self.pay(), row)
        self.arrive("Copy.pdf")
        self.assertFalse(self.told(self.pay())["documents"])

    def test_one_question_for_many_payments(self):
        self.arrive()
        lines = self.pay() + self.pay(-20.0) + self.pay(-3000.0)
        before = len(self.sent("GET", "/public/v1/search"))
        self.assertEqual(len(lines.ocost_documents()), 3)
        self.assertEqual(len(self.sent("GET", "/public/v1/search")), before + 1)

    def test_no_answer_is_not_no_document(self):
        self.arrive()
        with self.ocost_down():
            self.assertFalse(self.pay().ocost_documents())

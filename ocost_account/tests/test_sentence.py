from odoo.fields import Command
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.tests.common import OcostCase

DOLLARS = "invoices in dollars"
KINDS = ["invoice", "invoice_correction", "pro_forma", "tax_invoice"]


@tagged("post_install", "-at_install")
class TestSentence(OcostCase, AccountTestInvoicingCommon):
    """Bills Ocost only made searchable: it knows no currency of theirs, the
    bill in Odoo does."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.usd = cls.env.ref("base.USD")
        cls.eur = cls.env.ref("base.EUR")
        (cls.usd + cls.eur).active = True

    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        cls.company = cls.company_data["company"]
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.transaction.invalidate_ormcache()
        return res

    def bill(self, name, currency, amount, move_type="in_invoice", **vals):
        move = self.env["account.move"].create(
            {
                "move_type": move_type,
                "partner_id": self.partner.id,
                "invoice_date": "2026-11-12",
                "currency_id": currency.id,
                "invoice_line_ids": [
                    Command.create(
                        {"name": "Hosting", "price_unit": amount, "tax_ids": False}
                    )
                ],
                **vals,
            }
        )
        # Its page says dollars whatever it is in.
        self.attach(move, f"invoice, paid in dollars or euros {name}", f"{name}.pdf")
        return move

    def names(self, query, *parts, **kw):
        self.ocost.sentences[query] = list(parts)
        found = self.env["ocost.connection"].search_documents(query, read=True, **kw)
        return {r["name"] for r in found["results"]}

    def test_in_dollars_brings_no_euro_bill(self):
        self.bill("Dollars", self.usd, 1900)
        self.bill("Euros", self.eur, 1900)
        self.attach(self.partner, "invoices in dollars, on no bill", "Letter.pdf")
        self.run_job()
        kind = {"field": "kind", "values": KINDS}
        currency = {"field": "currency", "values": ["USD"]}
        self.assertEqual(self.names(DOLLARS, kind, currency), {"Dollars.pdf"})
        # First what Ocost read, then the others by their bills: both passes.
        read = self.bill("Read", self.usd, 20)
        euros = self.bill("Read in euros", self.eur, 20)
        self.run_job()
        for move, code in ((read, "USD"), (euros, "EUR")):
            line = self.line(move.attachment_ids)
            self.ocost.files[line.ocost_id]["status"] = "read"
            self.ocost.documents[line.sha256] = {"kind": "invoice", "currency": code}
        self.assertEqual(
            self.names(DOLLARS, kind, currency), {"Dollars.pdf", "Read.pdf"}
        )
        # All but dollars: what has no currency isn't one of them.
        self.assertEqual(
            self.names(DOLLARS, kind, {**currency, "excluded": True}),
            {"Euros.pdf", "Read in euros.pdf"},
        )
        # Taken off, both are there again.
        both = self.names(DOLLARS, kind, currency, off=["currency"])
        self.assertTrue({"Dollars.pdf", "Euros.pdf"} <= both)

    def test_the_bill_s_amount_day_and_side(self):
        self.bill("Big", self.eur, 900)
        self.bill("Small", self.eur, 500)
        self.bill("Sold", self.eur, 900, "out_invoice")
        self.bill("Old", self.eur, 900, invoice_date="2026-01-12")
        self.run_job()
        over = {"field": "gross", "gross_min": 500, "above": True, "currency": "EUR"}
        month = {"field": "issued", "since": "2026-11-01", "until": "2026-11-30"}
        sent = {"field": "direction", "values": ["outgoing"]}
        q = "invoice paid in dollars"
        self.ocost.documents = {}
        self.assertEqual(self.names(q, over), {"Big.pdf", "Sold.pdf", "Old.pdf"})
        least = {**over, "above": False}
        self.assertIn("Small.pdf", self.names(q, least))
        self.assertIn("Old.pdf", self.names(q, over))
        self.assertEqual(self.names(q, over, sent), {"Sold.pdf"})
        unknown = {"field": "something_new", "values": ["x"]}
        self.assertFalse(self.names(q, unknown), "what isn't known here is no")
        paid = {"field": "status", "values": ["paid"]}
        self.assertFalse(self.names(q, paid))
        unpaid = {"field": "status", "values": ["open"]}
        self.assertTrue(self.names(q, unpaid))
        # Of one Ocost read, its bill decides too.
        for line in self.env["ocost.file"].search([]):
            self.ocost.files[line.ocost_id]["status"] = "read"
            self.ocost.documents[line.sha256] = {"kind": "invoice"}
        self.assertFalse(self.names(q, paid))
        self.assertTrue(self.names(q, unpaid))
        self.assertTrue(month)

    def test_how_a_bill_was_paid_is_the_books_to_say(self):
        """By a bank's booking, by cash or not at all: Ocost is never asked."""
        bank = self.company_data["default_journal_bank"]
        cash = self.company_data["default_journal_cash"]
        by_bank, by_cash, _open = (
            self.bill(name, self.company.currency_id, 100)
            for name in ("By bank", "By cash", "Open")
        )
        (by_bank + by_cash).action_post()
        self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=by_cash.ids
        ).create({"journal_id": cash.id})._create_payments()
        line = self.env["account.bank.statement.line"].create(
            {
                "journal_id": bank.id,
                "amount": -100,
                "payment_ref": "Hosting",
                "partner_id": self.partner.id,
                "date": "2026-11-14",
            }
        )
        _liquidity, suspense, _other = line._seek_for_lines()
        payable = by_bank.line_ids.filtered(
            lambda x: x.account_id.account_type == "liability_payable"
        )
        suspense.account_id = payable.account_id
        (suspense + payable).reconcile()
        self.run_job()
        for row in self.env["ocost.file"].search([]):
            self.ocost.documents[row.sha256] = {"kind": "invoice"}
            self.ocost.files[row.ocost_id]["status"] = "read"
        search = self.env["ocost.connection"].search_documents
        for more, names in (
            ({"bank": "with"}, {"By bank.pdf"}),
            ({"bank": "without"}, {"By cash.pdf", "Open.pdf"}),
            ({"paid_by": str(bank.id)}, {"By bank.pdf"}),
            ({"paid_by": str(cash.id)}, {"By cash.pdf"}),
        ):
            for query in ("", "invoice"):
                found = search(query, more=more)
                self.assertEqual({r["name"] for r in found["results"]}, names, more)
        clerk = new_test_user(self.env, "clerk of none", groups="base.group_user")
        offered = self.env["ocost.connection"].with_user(clerk).search_info()
        self.assertNotIn("bank", offered["choices"])

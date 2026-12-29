from odoo.tests import HttpCase, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.tests.common import WithOcost

from .test_bank import WithPayments


@tagged("post_install", "-at_install")
class TestBankTour(WithPayments, WithOcost, AccountTestInvoicingCommon, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_ocost()

    def test_bills_from_the_search_on_a_payment(self):
        for number in ("H-1001", "H-1002"):
            row = self.arrive(
                f"{number}.pdf",
                number=number,
                seller={"name": "Hosting West AG"},
                totals={"gross": 20},
                vat_breakdown=[],
            )
            self.ocost.pages[row.sha256] = ["scaffolding"]
        self.pay(-900.0, "Rent November")
        line = self.pay(-40.0, "HOSTING WEST")
        self.start_tour("/odoo/ocost", "ocost_search_pays", login=self.env.user.login)
        bills = self.env["account.move"].search([("ref", "in", ["H-1001", "H-1002"])])
        self.assertEqual(bills.mapped("state"), ["draft", "draft"])
        self.assertFalse(line.is_reconciled)
        bills.partner_id = self.partner_a
        bills.action_post()
        tour = "ocost_search_pays_posted"
        self.start_tour("/odoo/ocost", tour, login=self.env.user.login)
        self.assertTrue(line.is_reconciled)
        self.assertEqual(bills.mapped("amount_residual"), [0, 0])

    def test_a_document_beside_a_payment(self):
        partner = {"name": "Keller", "vat": "DE111111117", "is_company": True}
        self.env["res.partner"].create(partner)
        self.arrive()
        for number, day in {"H-1001": "2026-10-20", "H-1002": "2026-10-28"}.items():
            seller = {"name": "Hosting West AG"}
            self.arrive(
                f"{number}.pdf",
                number=number,
                issue_date=day,
                seller=seller,
                totals={"gross": 20},
                vat_breakdown=[],
            )
        keller = self.pay()
        line = self.pay(-20.0, "HOSTING WEST", "2026-10-24")
        self.pay(-900.0, "Rent November")
        page = "account_accountant.action_bank_statement_line_transactions_kanban"
        url = f"/odoo/action-{page}?active_id={line.journal_id.id}"
        self.start_tour(url, "ocost_bank", login=self.env.user.login)
        bills = self.env["account.move"].search(
            [("ref", "in", ["R-20884", "H-1001", "H-1002"])]
        )
        self.assertEqual(sorted(bills.mapped("amount_total")), [20, 20, 119])
        state = {bill.ref: bill.state for bill in bills}
        drafts = dict.fromkeys(("H-1001", "H-1002"), "draft")
        self.assertEqual(state, {"R-20884": "posted", **drafts})
        self.assertTrue(keller.is_reconciled)

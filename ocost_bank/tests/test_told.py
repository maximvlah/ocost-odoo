from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.tests.common import OcostCase

from .test_bank import WithPayments


@tagged("post_install", "-at_install")
class TestTold(WithPayments, OcostCase, AccountTestInvoicingCommon):
    """The payments Ocost has, and what its own matching says of them."""

    def setUp(self):
        super().setUp()
        self.journal = self.company_data["default_journal_bank"]
        self.journal.ocost_bank = True

    def tell(self):
        self.env.ref("ocost_bank.cron_tell").method_direct_trigger()
        self.env.invalidate_all()
        return self.ocost.bank.get(f"account.journal,{self.journal.id}", {}).get(
            "lines", {}
        )

    def told_as(self, line):
        return f"account.bank.statement.line,{line.id}"

    def calls(self):
        return len(self.sent("PUT", "/public/v1/bank"))

    def says(self, line, *papers, **match):
        self.ocost.matches[self.told_as(line)] = {"documents": list(papers), **match}

    def test_a_payment_goes_over_once_and_when_it_changes(self):
        row = self.arrive()
        line = self.pay(account_number="DE02120300000000202051")
        said = self.tell()[self.told_as(line)]
        self.assertEqual(
            {k: said[k] for k in ("amount", "date", "purpose", "matched", "files")},
            {
                "amount": "-119.00",
                "date": "2026-11-14",
                "purpose": "BAUSTOFF KELLER BERLIN",
                "matched": False,
                "files": [],
            },
        )
        self.assertEqual(said["iban"], "DE02120300000000202051")
        before = self.calls()
        self.tell()
        self.assertEqual(self.calls(), before, "nothing changed")
        line.ocost_book(row.attachment, checked=True)
        said = self.tell()[self.told_as(line)]
        self.assertEqual((said["matched"], said["files"]), (True, [row.ocost_id]))
        line.action_undo_reconciliation()
        self.assertFalse(self.tell()[self.told_as(line)]["matched"])
        ref = self.told_as(line)
        line.unlink()
        self.assertNotIn(ref, self.tell())

    def test_only_where_an_administrator_says_so(self):
        self.journal.ocost_bank = False
        self.pay()
        self.tell()
        self.assertFalse(self.ocost.bank)
        clerk = new_test_user(self.env, "clerk", groups="account.group_account_manager")
        with self.assertRaises(Exception):  # noqa: B017  (which one is Odoo's)
            self.journal.with_user(clerk).ocost_bank = True
        self.journal.ocost_bank = True
        self.assertTrue(self.tell())
        self.journal.ocost_bank = False
        self.tell()
        self.assertFalse(self.ocost.bank, "switched off, it is forgotten")
        self.assertFalse(self.env["ocost.bank.line"].search([]))

    def test_more_than_go_over_at_once(self):
        for _i in range(3):
            self.pay()
        with self.patch_lines(2):
            self.assertEqual(len(self.tell()), 3)
        self.assertEqual(self.calls(), 2)

    def patch_lines(self, most):
        from unittest.mock import patch

        return patch("odoo.addons.ocost_bank.models.told.LINES", most)

    def test_why_ocost_takes_none(self):
        self.pay()
        self.ocost.bank_no = "urn:ocost:bank:off"
        self.tell()
        self.assertIn("switched off", self.journal.ocost_problem)
        self.assertFalse(self.connection.problem, "the files go on")
        self.ocost.bank_no = None
        self.assertTrue(self.tell())
        self.assertFalse(self.journal.ocost_problem)
        self.pay()
        with self.ocost_down():
            self.tell()
        self.assertFalse(self.journal.ocost_problem, "nothing it can do about it")
        self.assertIn("be reached", self.connection.problem)

    def test_what_ocost_says_goes_first(self):
        """A payment of another sum than the bill's: only Ocost can tell."""
        row, line = self.arrive(), self.pay(-116.62)
        self.tell()
        fits = {"amount": "skonto", "payee": True}
        self.says(line, self.ocost.paper(row.ocost_id, **fits), sure=True)
        told = line.ocost_documents()[line.id]
        self.assertTrue(told["sure"])
        self.assertIn("supplier, amount less the discount", told["said"])
        self.assertEqual(told["documents"][0]["id"], row.attachment)

    def test_several_paid_together(self):
        first = self.arrive()
        second = self.arrive("R-20885.pdf", number="R-20885")
        line = self.pay(-238.0)
        self.tell()
        papers = [self.ocost.paper(r.ocost_id) for r in (first, second)]
        self.says(line, *papers, sure=True)
        told = line.ocost_documents()[line.id]
        self.assertTrue(told["sure"])
        self.assertIn("together: 2", told["said"])
        # One of them this payment can't be for: not all it paid is there.
        second.expense = "yes"
        told = line.ocost_documents()[line.id]
        self.assertFalse(told["sure"])
        self.assertEqual(len(told["documents"]), 1)

    def test_ocost_finds_none(self):
        """The same amount is still shown, and no longer sure."""
        self.arrive()
        line = self.pay()
        self.assertTrue(line.ocost_documents()[line.id]["sure"], "not told yet")
        self.tell()
        told = line.ocost_documents()[line.id]
        self.assertEqual((told["sure"], len(told["documents"])), (False, 1))
        self.ocost.bank_no = "urn:ocost:bank:off"
        self.ocost.bank.clear()
        self.assertTrue(line.ocost_documents()[line.id]["sure"], "as without it")

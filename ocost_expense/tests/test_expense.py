from typing import Any
from unittest.mock import patch

from odoo.fields import Command
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.client import Client
from odoo.addons.ocost.tests.common import TOKEN, OcostCase, pdf
from odoo.addons.ocost_account.tests.test_bill import INVOICE

MIRA = {"id": "p-1", "name": "Mira Sommerfeld", "email": "mira@muster.example"}
JON = {"id": "p-2", "name": "Jon Brandt", "email": "jon@muster.example"}
ONE: dict[str, Any] = {
    "document_id": "d-1",
    "kind": "invoice",
    "state": "waiting",
    "part_of": None,
    "person": MIRA,
    "paid_with": "own_money",
    "approved_by": None,
    "approved_at": None,
    "number": "R-20884",
    "supplier": "Baustoff Keller GmbH",
    "issue_date": "2026-11-12",
    "gross": 119,
    "owed": 119,
    "currency": "EUR",
    "booked_currency": "EUR",
    "booked_gross": 119,
}
APPROVED = {
    "state": "approved",
    "approved_by": "Jana Fischer",
    "approved_at": "2026-11-14T09:00:00Z",
}


@tagged("post_install", "-at_install")
class TestExpense(OcostCase, AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mira = cls.employee("Mira S.", "Mira@Muster.example")
        cls.clerk = new_test_user(
            cls.env,
            "clerk",
            groups="base.group_user,account.group_account_manager,"
            "hr_expense.group_hr_expense_manager",
            company_id=cls.company.id,
            company_ids=[Command.set(cls.company.ids)],
        )

    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        # The accounting tests' own company, connected alone.
        cls.company = cls.company_data["company"]
        cls.company.currency_id = cls.env.ref("base.EUR")
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.registry.clear_cache()
        return res

    @classmethod
    def employee(cls, name, email):
        return (
            cls.env["hr.employee"]
            .sudo()
            .create({"name": name, "work_email": email, "company_id": cls.company.id})
        )

    def turn(self):
        """What a minute brings, both ways."""
        self.run_job("fetch")
        self.run_job()

    def hand_in(self, *expenses, name="R-20884.pdf", asked=False, **document):
        """An invoice handed in through Ocost, known to be an expense already."""
        file_id = self.ocost.upload(name, pdf(name), **{**INVOICE, **document})
        self.ocost.expenses[file_id] = list(expenses)
        if asked:
            self.ocost.asked.add(file_id)
        self.turn()
        return file_id

    def line_of(self, file_id):
        return self.env["ocost.file"].search([("ocost_id", "=", file_id)])

    def expenses(self):
        return self.env["hr.expense"].search([("company_id", "=", self.company.id)])

    def bills(self):
        return self.env["account.move"].search([("company_id", "=", self.company.id)])

    def words(self, record):
        return " ".join(record.message_ids.mapped("body"))

    def told(self, file_id):
        """The expenses Ocost holds of a file."""
        records = self.ocost.files[file_id]["records"][self.ocost.tokens[TOKEN]["id"]]
        return [r for r in records if r["kind"] == "expense"]

    def by_clerk(self, record):
        return record.with_user(self.clerk).with_company(self.company)

    # Ocost to Odoo

    def test_a_draft_expense_with_its_receipt_and_no_bill(self):
        file_id = self.hand_in({**ONE, **APPROVED})
        expense = self.expenses()
        self.assertEqual(len(expense), 1)
        self.assertEqual(
            (expense.state, expense.payment_mode), ("draft", "own_account")
        )
        self.assertEqual(expense.employee_id, self.mira, "by the address in any case")
        self.assertEqual(expense.name, "Baustoff Keller GmbH, R-20884")
        self.assertEqual(str(expense.date), "2026-11-12")
        self.assertEqual(expense.total_amount_currency, 119)
        self.assertEqual(expense.currency_id.name, "EUR")
        self.assertFalse(expense.product_id, "the category is a person's to choose")
        self.assertEqual(expense.message_main_attachment_id, expense.attachment_ids)
        self.assertEqual(bytes(expense.attachment_ids.raw), pdf("R-20884.pdf"))
        self.assertFalse(self.bills(), "the supplier has the money")
        said = self.words(expense)
        for word in ("Mira Sommerfeld", "Jana Fischer", "Baustoff Keller"):
            self.assertIn(word, said)
        [record] = self.told(file_id)
        self.assertEqual(record["ref"], f"hr.expense,{expense.id}")
        facts = record["facts"]
        self.assertEqual(facts["document_id"], "d-1")
        self.assertEqual((facts["state"], facts["paid"]), ("draft", "no"))
        self.assertEqual((facts["gross"], facts["currency"]), ("119.00", "EUR"))
        self.assertFalse(self.sent(), "the receipt isn't sent back")
        row = self.line_of(file_id)
        self.assertEqual((row.state, row.reason, row.aside), ("done", False, False))

    def test_the_same_said_again_changes_nothing(self):
        file_id = self.hand_in({**ONE, **APPROVED})
        expense = self.expenses()
        messages = expense.message_ids
        for _ in range(2):
            self.ocost.spend(file_id, {**ONE, **APPROVED})
            self.turn()
        self.assertEqual(self.expenses(), expense)
        self.assertEqual(expense.message_ids, messages)

    def test_approved_later_is_said_and_not_done(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.assertNotIn("Jana Fischer", self.words(expense))
        self.ocost.spend(file_id, {**ONE, **APPROVED})
        self.turn()
        self.assertIn("Jana Fischer", self.words(expense))
        self.assertEqual(expense.state, "draft", "approving here is Odoo's")

    def test_asked_waits_without_a_bill(self):
        file_id = self.hand_in(asked=True)
        row = self.line_of(file_id)
        self.assertFalse(self.bills() or self.expenses())
        self.assertIn("asks", row.reason)
        [shown] = [
            one
            for one in self.connection.with_company(self.company).sync_status()["rows"]
            if one["id"] == row.id
        ]
        self.assertIn("asks", shown["reason"])
        self.assertFalse(shown["folder"], "the reason shows, not the folder")
        self.ocost.spend(file_id, ONE)
        self.turn()
        self.assertEqual(len(self.expenses()), 1)
        self.assertFalse(self.bills() or row.reason)

    def test_asked_and_nobodys_is_a_bill_after_all(self):
        file_id = self.hand_in(asked=True)
        self.ocost.spend(file_id)
        self.turn()
        self.turn()
        self.assertEqual(self.bills().ref, "R-20884")
        self.assertFalse(self.expenses())
        self.assertFalse(self.line_of(file_id).reason)

    def test_nobody_with_this_address_waits_for_one(self):
        file_id = self.hand_in({**ONE, "person": JON})
        row = self.line_of(file_id)
        self.assertFalse(self.bills() or self.expenses())
        self.assertIn("jon@muster.example", row.reason)
        self.employee("Jon Brandt", "other@muster.example")
        self.turn()
        self.assertFalse(self.expenses(), "never by the name")
        jon = self.employee("J. Brandt", "jon@muster.example")
        self.turn()
        self.assertEqual(self.expenses().employee_id, jon)
        self.assertFalse(row.reason)

    def test_two_with_one_address_and_nobody_signed_in(self):
        self.employee("Mira again", "mira@muster.example")
        file_id = self.hand_in(ONE)
        self.assertIn("Several", self.line_of(file_id).reason)
        file_id = self.hand_in(
            {**ONE, "document_id": "d-2", "person": {**MIRA, "email": None}},
            name="B.pdf",
        )
        self.assertIn("Mira Sommerfeld", self.line_of(file_id).reason)
        self.assertFalse(self.bills() or self.expenses())

    def test_an_employee_of_another_company_is_none(self):
        other = self.env["res.company"].create({"name": "Elsewhere"})
        self.mira.company_id = other
        self.hand_in(ONE)
        self.assertFalse(self.bills() or self.expenses())

    def test_a_change_there_changes_what_nobody_changed_here(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.by_clerk(expense).name = "Drill"
        credited = {**ONE, "owed": 95.2, "supplier": "Keller"}
        self.ocost.spend(file_id, credited)
        self.turn()
        self.assertEqual(expense.name, "Drill", "Odoo wins")
        self.assertEqual(expense.total_amount_currency, 95.2)
        self.assertIn("Left as it is here", self.words(expense))
        self.ocost.spend(file_id, {**credited, "supplier": "Keller KG"})
        self.turn()
        self.assertEqual(expense.name, "Drill", "and goes on winning")

    def test_less_is_owed_in_another_currency(self):
        """What is paid back is the amount in the company's currency."""
        usd = self.env.ref("base.USD")
        usd.active = True
        self.env["res.currency.rate"].create(
            {
                "name": "2026-01-01",
                "currency_id": usd.id,
                "company_id": self.company.id,
                "rate": 1.25,
            }
        )
        dollars = {**ONE, "currency": "USD", "gross": 100, "owed": 100}
        file_id = self.hand_in(dollars)
        expense = self.expenses()
        self.assertEqual(expense.total_amount, 80)
        self.ocost.spend(file_id, {**dollars, "owed": 50})
        self.turn()
        expense.invalidate_recordset()
        self.assertEqual(
            (expense.total_amount_currency, expense.total_amount), (50, 40)
        )
        self.by_clerk(expense).total_amount = 45  # The bank's rate.
        self.ocost.spend(file_id, {**dollars, "owed": 25})
        self.turn()
        self.assertEqual(expense.total_amount, 45, "a person's own")

    def test_past_a_draft_nothing_is_written(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.submitted(expense)
        self.ocost.spend(file_id, {**ONE, "owed": 95.2})
        self.turn()
        self.assertEqual(expense.total_amount_currency, 119)
        self.assertIn("95.2", self.words(expense))

    def test_somebody_elses_after_all(self):
        jon = self.employee("Jon", JON["email"])
        file_id = self.hand_in(ONE)
        self.ocost.spend(file_id, {**ONE, "person": JON})
        self.turn()
        self.assertEqual(self.expenses().employee_id, jon)

    def test_somebody_elses_odoo_does_not_know(self):
        file_id = self.hand_in(ONE)
        self.ocost.spend(file_id, {**ONE, "person": JON})
        self.turn()
        self.assertFalse(self.expenses(), "not the wrong person's")
        self.assertIn(JON["email"], self.line_of(file_id).reason)
        self.assertTrue(self.kept(file_id))

    def test_somebody_elses_after_somebody_worked_on_it(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.by_clerk(expense).name = "Drill"
        self.ocost.spend(file_id, {**ONE, "person": JON})
        self.turn()
        self.assertEqual((expense.name, expense.employee_id), ("Drill", self.mira))
        self.assertIn(JON["email"], self.words(expense))

    def test_undone_there(self):
        """A draft nobody touched goes, and the invoice is a bill."""
        file_id = self.hand_in(ONE)
        self.ocost.spend(file_id)
        self.turn()
        self.turn()
        self.assertFalse(self.expenses())
        self.assertEqual(self.bills().ref, "R-20884")

    def test_undone_there_after_somebody_worked_on_it(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.by_clerk(expense).message_post(body="Which site?", message_type="comment")
        self.ocost.spend(file_id)
        self.turn()
        self.turn()
        self.assertEqual(self.expenses(), expense)
        self.assertIn("nobody", self.words(expense))
        self.assertFalse(self.bills(), "never both")

    def test_a_credit_note_lies_with_its_expense(self):
        self.hand_in(ONE)
        self.hand_in(
            {**ONE, "document_id": "d-2", "part_of": "d-1", "owed": None},
            name="Credit.pdf",
            kind="credit_note",
        )
        expense = self.expenses()
        self.assertEqual(len(expense), 1)
        self.assertEqual(len(expense.attachment_ids), 2)
        self.assertFalse(self.bills())

    def test_two_in_one_file(self):
        jon = self.employee("Jon", JON["email"])
        two = {**ONE, "document_id": "d-2", "person": JON, "gross": 7, "owed": 7}
        file_id = self.hand_in(ONE, two)
        self.assertEqual(self.expenses().employee_id, self.mira | jon)
        self.assertEqual([len(e.attachment_ids) for e in self.expenses()], [1, 1])
        ids = {r["facts"]["document_id"] for r in self.told(file_id)}
        self.assertEqual(ids, {"d-1", "d-2"})

    def test_a_file_a_person_keeps_somewhere_stays_there(self):
        """Uploaded here on a record of no booking: the expense has a copy."""
        there = self.attach(self.partner_a, "R-20884")
        self.turn()
        [file_id] = self.ocost.files
        self.ocost.spend(file_id, ONE)
        self.turn()
        expense = self.expenses()
        self.assertEqual((there.res_model, there.exists()), ("res.partner", there))
        self.assertEqual(expense.attachment_ids.checksum, there.checksum)
        self.assertEqual(len(self.told(file_id)), 1)
        self.by_clerk(expense).unlink()
        self.turn()
        self.assertIn(file_id, self.ocost.files)
        self.assertFalse(self.told(file_id))
        self.assertEqual(self.line_of(file_id).res_model, "res.partner")

    def test_nothing_owed_makes_none(self):
        self.hand_in({**ONE, "owed": 0})
        self.assertFalse(self.bills() or self.expenses())

    def test_a_currency_that_is_off(self):
        self.env.ref("base.JPY").active = False
        self.hand_in({**ONE, "currency": "JPY", "gross": 9000, "owed": 9000})
        expense = self.expenses()
        self.assertEqual(expense.currency_id.name, "EUR")
        self.assertEqual(expense.total_amount_currency, 119, "as Ocost booked it")
        self.assertIn("JPY", self.words(expense))
        self.hand_in(
            {**ONE, "document_id": "d-2", "currency": "JPY", "booked_currency": None},
            name="B.pdf",
        )
        other = self.expenses() - expense
        self.assertEqual(other.total_amount_currency, 0, "a guess would be paid")

    def test_what_was_there_before_makes_none(self):
        name = "Old.pdf"
        file_id = self.ocost.upload(name, pdf(name), **INVOICE)
        self.ocost.expenses[file_id] = [ONE]
        self.ocost.files[file_id]["created_at"] = "2025-01-01T00:00:00Z"
        self.ocost.events.clear()
        self.connection.list_until = False
        self.turn()
        self.assertTrue(self.line_of(file_id))
        self.assertFalse(self.bills() or self.expenses())

    def test_an_older_ocost(self):
        """It says nothing of expenses, and everything is as it was."""
        self.ocost.tells_expenses = False
        file_id = self.hand_in(ONE)
        self.assertEqual(self.bills().ref, "R-20884")
        self.assertFalse(self.expenses() or self.told(file_id))
        asked = [c for c in self.ocost.calls if c[1].endswith("/expenses")]
        self.assertFalse(asked)

    def test_books_in_ocost(self):
        self.ocost.books_here = True
        file_id = self.hand_in(ONE)
        self.assertFalse(self.bills() or self.expenses())
        self.assertIn("Ocost", self.line_of(file_id).reason)

    def test_the_receipt_goes_nowhere_else(self):
        """Odoo's own reading of receipts costs money, and sends them away."""
        asked = []
        name = "_message_set_main_attachment_id"
        with patch.object(
            type(self.env["hr.expense"]),
            name,
            lambda _self, files, *a, **k: files and asked.append(files),
        ):
            self.hand_in({**ONE, "gross": None, "owed": None})
        self.assertEqual(len(self.expenses()), 1)
        self.assertFalse(asked)

    # Never two

    def test_a_draft_bill_nobody_touched_makes_room(self):
        file_id = self.hand_in()
        self.assertEqual(self.bills().state, "draft")
        self.ocost.spend(file_id, ONE)
        self.turn()
        self.assertFalse(self.bills())
        self.assertEqual(len(self.expenses().attachment_ids), 1)
        [record] = self.told(file_id)
        self.assertEqual(record["facts"]["document_id"], "d-1")

    def test_asked_later_takes_the_draft_bill_away(self):
        file_id = self.hand_in()
        self.ocost.spend(file_id, asked=True)
        self.turn()
        self.assertFalse(self.bills() or self.expenses())
        self.assertTrue(self.kept(file_id))

    def test_a_bill_somebody_worked_on_stays(self):
        def comment(bill):
            bill.message_post(body="Whose?", message_type="comment")

        def attach(bill):
            bill.env["ir.attachment"].create(
                {
                    "name": "x.txt",
                    "raw": b"x",
                    "res_model": bill._name,
                    "res_id": bill.id,
                }
            )

        def write(bill):
            bill.narration = "Site 4"

        def add_line(bill):
            line = {"name": "Cement", "price_unit": 1, "tax_ids": False}
            bill.invoice_line_ids = [Command.create(line)]

        def plan(bill):
            bill.activity_schedule("mail.mail_activity_data_todo", user_id=bill.env.uid)

        for n, work in enumerate((comment, attach, write, add_line, plan)):
            with self.subTest(work.__name__):
                name = f"R-{n}.pdf"
                file_id = self.hand_in(name=name, number=f"R-{n}")
                bill = self.bills().filtered(lambda m, n=n: m.ref == f"R-{n}")
                work(self.by_clerk(bill))
                self.ocost.spend(file_id, {**ONE, "document_id": f"d-{n}"})
                self.turn()
                self.assertTrue(bill.exists())
                self.assertFalse(self.expenses(), "a bill and an expense pay twice")
                self.assertIn("Mira Sommerfeld", self.words(bill))
                self.assertTrue(self.line_of(file_id).reason)

    def test_a_bill_somebody_made_stays(self):
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "company_id": self.company.id,
                "invoice_date": "2026-11-12",
            }
        )
        self.env["ir.attachment"].create(
            {
                "name": "Typed.pdf",
                "raw": pdf("R-20884.pdf"),
                "res_model": "account.move",
                "res_id": bill.id,
            }
        )
        self.hand_in(ONE)
        self.assertFalse(self.expenses())
        self.assertTrue(bill.exists())
        self.assertIn("Mira Sommerfeld", self.words(bill))

    def handed_in_here(self, employee):
        there = self.env["hr.expense"].create(
            {
                "name": "Drill",
                "employee_id": employee.id,
                "company_id": self.company.id,
                "total_amount_currency": 119,
            }
        )
        self.env["ir.attachment"].create(
            {
                "name": "Mine.pdf",
                "raw": pdf("R-20884.pdf"),
                "res_model": "hr.expense",
                "res_id": there.id,
            }
        )
        return there

    def test_the_same_receipt_handed_in_here_too(self):
        there = self.handed_in_here(self.mira)
        self.assertFalse(self.sent(), "people's own never go over")
        file_id = self.hand_in({**ONE, **APPROVED})
        self.assertEqual(self.expenses(), there)
        self.assertEqual((there.name, len(there.attachment_ids)), ("Drill", 1))
        self.assertIn("Jana Fischer", self.words(there))
        self.assertEqual(len(self.told(file_id)), 1)

    def test_the_same_receipt_under_another_name(self):
        jon = self.employee("Jon", JON["email"])
        there = self.handed_in_here(jon)
        file_id = self.hand_in(ONE)
        self.assertEqual(self.expenses(), there, "never a second one")
        self.assertIn("Here it is the expense of Jon", self.words(there))
        self.posted(there)
        self.pay(there)
        self.run_job()
        [record] = self.told(file_id)
        self.assertEqual(record["facts"]["paid"], "no", "Mira has nothing yet")

    def test_a_receipt_whose_invoice_comes_later(self):
        """One purchase: the expense somebody works on becomes the invoice's,
        whichever of the two files is looked at first."""
        for n, invoice_first in enumerate((False, True)):
            with self.subTest(invoice_first=invoice_first):
                slip, whole = f"slip-{n}", f"whole-{n}"
                receipt = self.hand_in(
                    {**ONE, "document_id": slip}, name=f"Slip {n}.pdf", number=None
                )
                expense = self.line_of(receipt).expense_ids.expense_id
                self.submitted(expense)
                part = {**ONE, "document_id": slip, "part_of": whole, "owed": None}
                if not invoice_first:
                    self.ocost.spend(receipt, part)
                invoice = self.hand_in(
                    {**ONE, "document_id": whole}, name=f"Invoice {n}.pdf", number=None
                )
                self.ocost.spend(receipt, part)
                self.turn()
                self.turn()
                self.assertTrue(expense.exists())
                self.assertEqual(self.line_of(invoice).expense_ids.expense_id, expense)
                self.assertEqual(len(self.expenses()), n + 1)
                self.assertEqual(len(expense.attachment_ids), 2)
                [record] = self.told(invoice)
                self.assertEqual(record["facts"]["document_id"], whole)

    def test_read_again_it_has_another_id(self):
        file_id = self.hand_in(ONE)
        expense = self.submitted(self.expenses())
        self.ocost.spend(file_id, {**ONE, "document_id": "d-9"})
        self.turn()
        self.assertEqual(self.expenses(), expense)
        self.assertEqual(self.told(file_id)[0]["facts"]["document_id"], "d-9")

    def test_a_bill_deleted_makes_room(self):
        """As it said itself that it isn't to be paid."""
        file_id = self.hand_in()
        bill = self.by_clerk(self.bills())
        bill.narration = "Site 4"
        self.ocost.spend(file_id, ONE)
        self.turn()
        bill.unlink()
        self.run_job()
        self.assertIn(file_id, self.ocost.files, "not in Ocost's Trash")
        self.turn()
        self.assertEqual(self.expenses().employee_id, self.mira)

    def test_a_bill_cancelled_makes_room(self):
        file_id = self.hand_in()
        bill = self.by_clerk(self.bills())
        bill.narration = "Site 4"
        self.ocost.spend(file_id, ONE)
        self.turn()
        bill.button_cancel()
        self.run_job("compare")
        self.connection.compared_at = False
        self.turn()
        self.turn()
        self.assertEqual(len(self.expenses()), 1)

    def test_a_bill_typed_without_the_file(self):
        keller = self.env["res.partner"].create(
            {"name": "Baustoff Keller GmbH", "vat": "DE111111117", "is_company": True}
        )
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "company_id": self.company.id,
                "partner_id": keller.id,
                "ref": "R-20884",
                "invoice_date": "2026-11-12",
            }
        )
        self.hand_in(ONE)
        self.assertFalse(self.expenses())
        self.assertIn("Mira Sommerfeld", self.words(bill))

    def test_what_is_said_while_ocost_answers_counts(self):
        file_id = self.hand_in()
        bill, ask = self.bills(), Client.expenses

        def slowly(client, asked):
            self.by_clerk(bill).message_post(body="Whose?", message_type="comment")
            return ask(client, asked)

        self.ocost.spend(file_id, ONE)
        with patch.object(Client, "expenses", slowly):
            self.turn()
        self.assertTrue(bill.exists())
        self.assertFalse(self.expenses())

    def test_a_draft_bill_from_before_says_it_too(self):
        file_id = self.hand_in()
        bill = self.bills()
        self.connection.connected_at = "2099-01-01"
        bill.sudo().narration = "Connected again since"
        self.line_of(file_id).made = False
        self.ocost.spend(file_id, ONE)
        self.turn()
        self.assertIn("Mira Sommerfeld", self.words(bill))
        self.assertFalse(self.expenses())

    # Odoo to Ocost

    def tools(self):
        return self.env["product.product"].create(
            {"name": "Tools", "can_be_expensed": True, "standard_price": 0}
        )

    def submitted(self, expense):
        expense = self.by_clerk(expense)
        expense.product_id = self.tools()
        expense.total_amount_currency = expense.total_amount_currency or 119
        expense.sheet_id = self.env["hr.expense.sheet"].create(
            {
                "name": "November",
                "employee_id": expense.employee_id.id,
                "company_id": self.company.id,
                "expense_line_ids": [Command.link(expense.id)],
            }
        )
        expense.sheet_id.action_submit_sheet()
        return expense

    def test_refused(self):
        file_id = self.hand_in(ONE)
        expense = self.submitted(self.expenses())
        expense.sheet_id._do_refuse("Private")
        self.run_job()
        [record] = self.told(file_id)
        self.assertEqual(record["facts"]["state"], "refused")

    def posted(self, expense):
        self.submitted(expense)
        sheet = expense.sheet_id.sudo().with_company(self.company)
        sheet._do_approve()
        sheet.action_sheet_move_post()
        move = expense._ocost_entry()
        if move.state == "draft":
            move.action_post()

    def pay(self, expense):
        register = self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=expense._ocost_entry().ids
        )
        register.create({"payment_date": "2026-12-23"})._create_payments()

    def test_posted_then_paid_back(self):
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.posted(expense)
        self.run_job()
        [record] = self.told(file_id)
        self.assertEqual(
            (record["facts"]["state"], record["facts"]["paid"]), ("posted", "no")
        )
        self.pay(expense)
        self.run_job()
        [record] = self.told(file_id)
        self.assertEqual(record["facts"]["paid"], "yes")
        self.assertEqual(record["facts"]["paid_on"], "2026-12-23")
        messages = self.words(expense)
        self.assertNotIn("not a bill to pay", self.words(expense._ocost_entry()))
        self.ocost.spend(file_id, {**ONE, **APPROVED})
        self.turn()
        self.assertIn("Jana Fischer", self.words(expense))
        self.assertNotIn("Jana Fischer", messages)
        self.assertNotIn("Jana", self.words(expense._ocost_entry()))

    def test_a_cancelled_entry_is_no_paying_back(self):
        """Odoo takes the entry off the expense, which is to be posted again."""
        file_id = self.hand_in(ONE)
        expense = self.expenses()
        self.posted(expense)
        entry = expense._ocost_entry()
        entry.button_draft()
        entry.button_cancel()
        self.run_job()
        [record] = self.told(file_id)
        facts = record["facts"]
        self.assertEqual((facts["state"], facts["paid"]), ("draft", "no"))

    def test_split_there(self):
        file_id = self.hand_in(ONE)
        expense = self.by_clerk(self.expenses())
        expense.product_id = self.tools()
        expense.total_amount_currency = 119
        action = expense.action_split_wizard()
        self.by_clerk(self.env["hr.expense.split.wizard"]).browse(
            action["res_id"]
        ).action_split_expense()
        self.run_job()
        records = self.told(file_id)
        self.assertEqual(len(records), 2)
        self.assertEqual({r["facts"]["document_id"] for r in records}, {"d-1"})
        self.assertEqual(
            sum(float(r["facts"]["gross"]) for r in records), 119, "each its part"
        )

    def kept(self, file_id):
        """Whether the receipt lies in Odoo, in a folder."""
        row = self.line_of(file_id)
        # The folder is closed to all but administrators.
        there = self.env["ir.attachment"].sudo().browse(row.attachment).exists()
        self.assertNotEqual(there.res_model, "hr.expense")
        return there and row.aside

    def test_a_draft_deleted_here(self):
        file_id = self.hand_in(ONE)
        self.by_clerk(self.expenses()).unlink()
        self.assertTrue(self.kept(file_id))
        self.run_job()
        self.assertIn(file_id, self.ocost.files, "not in Ocost's Trash")
        self.assertFalse(self.told(file_id))
        self.assertIn("deleted", self.line_of(file_id).reason)
        self.ocost.spend(file_id, {**ONE, **APPROVED})
        self.turn()
        self.run_job("compare")
        self.turn()
        self.assertFalse(self.expenses(), "not made again by itself")
        self.assertIn(file_id, self.ocost.files)

    def test_deleted_with_its_credit_note(self):
        self.hand_in(ONE)
        credit = self.hand_in(
            {**ONE, "document_id": "d-2", "part_of": "d-1", "owed": None},
            name="Credit.pdf",
        )
        self.expenses().unlink()
        self.run_job()
        self.assertTrue(self.kept(credit))
        self.assertIn(credit, self.ocost.files)

    def test_deleted_after_its_receipt(self):
        file_id = self.hand_in(ONE)
        expense = self.by_clerk(self.expenses())
        expense.attachment_ids.unlink()
        self.run_job("compare")
        self.turn()
        self.assertEqual(len(self.told(file_id)), 1, "still told of")
        expense.unlink()
        self.turn()
        self.turn()
        self.assertTrue(self.kept(file_id))
        self.assertIn(file_id, self.ocost.files)
        self.assertFalse(self.expenses())

    def test_ones_own_expense_posted_and_cancelled(self):
        """Odoo copies its receipt onto the entry: no invoice of a supplier's."""
        expense = self.handed_in_here(self.mira)
        self.posted(expense)
        entry = expense._ocost_entry()
        self.assertTrue(
            self.env["ir.attachment"].search(
                [("res_model", "=", "account.move"), ("res_id", "=", entry.id)]
            )
        )
        self.run_job()
        self.assertFalse(self.sent())
        entry.button_draft()
        entry.button_cancel()
        self.run_job()
        self.assertFalse(self.sent())

    def test_peoples_own_receipts_never_go_over(self):
        self.hand_in(ONE)
        self.attach(self.expenses(), "A second one", name="Mine.pdf")
        self.turn()
        self.assertFalse(self.sent())

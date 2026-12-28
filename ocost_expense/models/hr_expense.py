from odoo import fields, models
from odoo.tools import float_repr

from odoo.addons.ocost.client import Json

# What Ocost shows of an expense, or what changes with it.
TOLD = {"name", "date", "state", "sheet_id", "payment_mode"}
TOLD |= {"total_amount_currency", "currency_id", "split_expense_origin_id"}
ENTRY = "account.move of an expense"  # How the outbox is told of one.


class OcostOutbox(models.Model):
    _inherit = "ocost.outbox"

    def _write_down(self) -> None:
        """Which files the expenses that changed are of: looked up only now,
        as nothing may be searched while records are being written."""
        noted = self.env.cr.precommit.data.get("ocost", {})
        expenses = self.env["hr.expense"].browse(noted.pop("hr.expense", ()))
        entries = list(noted.pop(ENTRY, ()))
        if entries:
            expenses |= expenses.search([("sheet_id.account_move_ids", "in", entries)])
        rows = expenses.exists()._ocost_lines().file_id
        if rows:
            noted.setdefault(None, set()).update(
                filter(None, rows.mapped("attachment"))
            )
        return super()._write_down()


class HrExpense(models.Model):
    _inherit = "hr.expense"

    # Odoo 19 has it itself.
    split_expense_origin_id = fields.Many2one(
        "hr.expense",
        string="Origin Split Expense",
        index="btree_not_null",
        copy=False,
        readonly=True,
        help="The expense this one was split off.",
    )

    def _write_multi(self, vals_list):
        res = super()._write_multi(vals_list)
        if self and self.pool.ready and self.env["ocost.connection"]._running():
            changed = zip(self._ids, vals_list, strict=True)
            ids = [i for i, vals in changed if TOLD & vals.keys()]
            self.env["ocost.outbox"]._note_records(self._name, ids)
        return res

    def _ocost_lines(self):
        # sudo: the job's own lines, looked up while anybody works on theirs.
        mine = self.sudo()
        return mine.env["ocost.expense"].search(
            [("expense_id", "in", (mine | mine.split_expense_origin_id).ids)]
        )

    def _ocost_parts(self):
        """With what was split off them: Ocost's one is paid back once all are."""
        return self | self.search([("split_expense_origin_id", "in", self.ids)])

    def unlink(self):
        """The receipt of a deleted draft stays, where files from Ocost lie."""
        env = self.sudo().env  # the job's lines, whoever deletes the expense
        lines = env["ocost.expense"].search([("expense_id", "in", self.ids)])
        rows = env["ocost.file"].search(
            [("res_model", "=", self._name), ("res_id", "in", self.ids)]
        )
        for row in rows.filtered("attachment"):
            if env["ir.attachment"].browse(row.attachment).exists():
                row._back_in_folder()
            elif row.direction == "in":
                # Somebody took the receipt off before: it comes once more.
                row._fetch_again(row.folder_id or row.put_in_id)
        for line in lines:
            words = line.connection_id._speaking().env
            line.file_id.expense_note = words._("Its expense was deleted in Odoo.")
        lines.expense_id = False
        (rows | lines.file_id)._again()
        return super().unlink()

    def _ocost_record(self) -> Json:
        record = super()._ocost_record()
        line = self._ocost_lines()[:1]
        if line:
            facts = self.sudo()._ocost_expense_facts()  # its entry is the books'
            if line.other:  # Another's is paid back, not whose Ocost knows.
                facts = {**facts, "paid": "no", "paid_on": None}
            record["kind"] = "expense"
            record["facts"] = {**facts, "document_id": line.document_id}
        return record

    def _ocost_entry(self):
        """Its entry in the books, which is its whole report's."""
        entries = self.sheet_id.account_move_ids
        return entries.filtered(lambda m: m.state != "cancel")[:1] or entries[:1]

    def _ocost_expense_facts(self) -> Json:
        """What became of it. Paid back is only what its own entry says: the
        expense's state says so of a cancelled one and of the company's card."""
        move, day = self._ocost_entry(), fields.Date.to_string
        state = {"posted": "posted", "cancel": "cancelled"}.get(move.state, "draft")
        facts = {
            "state": "refused" if self.state == "refused" else state,
            "date": day(self.date) or None,
            "currency": self.currency_id.name,
            "gross": float_repr(
                self.total_amount_currency, self.currency_id.decimal_places
            ),
            "paid": "no",
        }
        if move.state == "posted" and self.payment_mode != "company_account":
            paid = {"paid": "yes", "in_payment": "yes", "partial": "partly"}
            facts["paid"] = paid.get(move.payment_state, "no")
        if facts["paid"] == "yes":
            days = move._get_reconciled_amls().mapped("date")
            facts["paid_on"] = day(max(days)) if days else None
        return facts


class HrExpenseSplitWizard(models.TransientModel):  # pylint: disable=no-wizard-in-models
    _inherit = "hr.expense.split.wizard"

    def action_split_expense(self):
        """Odoo 18 doesn't keep what was split off which."""
        res = super().action_split_expense()
        [[_field, _in, ids]] = res["domain"]
        parts = self.env["hr.expense"].browse(ids) - self.expense_id
        origin = self.expense_id.split_expense_origin_id or self.expense_id
        parts.split_expense_origin_id = origin
        return res


class AccountMove(models.Model):
    _inherit = "account.move"

    def _write_multi(self, vals_list):
        """Posted or paid, the expense behind the entry isn't always written."""
        res = super()._write_multi(vals_list)
        if self and self.pool.ready and self.env["ocost.connection"]._running():
            changed = zip(self._ids, vals_list, strict=True)
            ids = [i for i, vals in changed if {"state", "payment_state"} & vals.keys()]
            self.env["ocost.outbox"]._note_records(ENTRY, ids)
        return res

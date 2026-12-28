import hashlib
from typing import Any, Literal

from odoo import api, fields, models
from odoo.tools import email_normalize

from odoo.addons.ocost.client import Json

EDITABLE = ("draft", "reported")  # Reported: on a report nobody has submitted.


class OcostExpense(models.Model):
    """One document somebody paid with their own money, and the one expense
    Odoo has of it. A draft, always: Odoo's people submit, approve, post and
    pay it back."""

    _name = "ocost.expense"
    _description = "Expense from Ocost"

    file_id = fields.Many2one(
        "ocost.file", required=True, ondelete="cascade", index=True
    )
    connection_id = fields.Many2one(
        "ocost.connection", required=True, ondelete="cascade", index=True
    )
    document_id = fields.Char(required=True, help="The document's id in Ocost.")
    expense_id = fields.Many2one("hr.expense", index="btree_not_null")
    made = fields.Boolean(help="There was an expense: deleted, it isn't made again.")
    person = fields.Char(help="Whose it is, by the person's id in Ocost.")
    email = fields.Char(help="Their address, while no employee has it.")
    wrote = fields.Json(help="What was written on it, to know what a person changed.")
    stamp = fields.Char(help="As the expense was left (`ocost.file._stamp`).")
    said = fields.Char(help="A digest of what was last said on it.")
    other = fields.Boolean(help="Odoo has it as another employee's.")

    _sql_constraints = [
        (
            "document_uniq",
            "unique (connection_id, document_id)",
            "Each document is one expense.",
        )
    ]

    # What Ocost says of it

    def _hold(self, one: Json, alone: bool) -> str | Literal[False]:
        """Makes Odoo hold this expense as Ocost says it is now; `alone` when
        its file holds no other. Returns why there is none."""
        self.ensure_one()
        person = one.get("person") or {}
        employee, why = self._employee(person.get("email"), person.get("name"))
        expense = self.expense_id or self._same_receipt(employee, alone)
        others = self.person not in (False, person.get("id"))
        if expense and others and not employee and self._untouched():
            # Somebody else's now, whom Odoo doesn't know.
            self._take_away()
            expense = self.expense_id
        if not expense:
            if self.made:
                return self.env._("Its expense was deleted in Odoo.")
            if not person:
                return self.file_id._asked_words()
            if one.get("owed") == 0:
                return False
            if not employee:
                self.email = person.get("email")
                return why
            self._make(self._values(one, employee))
            left = []
        else:
            left = self._bring_up(self._values(one, employee))
        strange = others and not employee  # Still the former one's, then.
        self.write({"email": False} | ({} if strange else {"person": person.get("id")}))
        if employee or not self.wrote:
            self.other = self.expense_id.employee_id != employee
        if self.other:
            whose = self.expense_id.employee_id.name
            why = self.env._("Here it is the expense of %s.", whose)
        self._say(one, left, why if strange or self.other else "")
        return False

    def _employee(self, email: str | None, name: str | None) -> tuple[Any, str]:
        """The one employee of this company with exactly this work address:
        never by a name."""
        none = self.env["hr.employee"]
        wanted = email_normalize(email or "")
        if not wanted:
            return none, self.env._("%s has no work email in Ocost yet.", name)
        company = self.connection_id.company_id
        found = none.search(
            [("company_id", "=", company.id), ("work_email", "ilike", wanted)]
        )
        found = found.filtered(lambda e: email_normalize(e.work_email) == wanted)
        if len(found) == 1:
            return found, ""
        if found:
            return none, self.env._("Several employees have the address %s.", wanted)
        return none, self.env._("No employee has the address %s.", wanted)

    def _values(self, one: Json, employee) -> Json:
        company = self.connection_id.company_id
        named = [one.get("supplier"), one.get("number")]
        currency, amount = one.get("currency"), one.get("owed")
        # Odoo's own would be a guess: an amount only with its currency.
        found = self.env["res.currency"].search([("name", "=", currency)], limit=1)
        if not found and one.get("booked_currency") == company.currency_id.name:
            amount = amount == one.get("gross") and one.get("booked_gross")
        elif not found:
            amount = 0
        values = {
            "name": ", ".join(x for x in named if x) or self.file_id.name,
            "date": one.get("issue_date") or False,
            "currency_id": (found or company.currency_id).id,
            "total_amount_currency": float(amount or 0),
        }
        return {**values, "employee_id": employee.id} if employee else values

    def _make(self, values: Json) -> None:
        """A draft without a category, which only a person can choose."""
        expense = self.env["hr.expense"].create(
            {
                **values,
                "company_id": self.connection_id.company_id.id,
                "payment_mode": "own_account",
            }
        )
        attachment = self.file_id._hang_on(expense)
        # Written, not `_message_set_main_attachment_id`: that one may send the
        # receipt to be read elsewhere, for money.
        expense.message_main_attachment_id = attachment
        self.write({"expense_id": expense.id, "made": True})
        self._remember(values)

    def _bring_up(self, values: Json) -> list[str]:
        """What changed in Ocost, on a draft and where Odoo still has what was
        written before. Returns the fields left as a person has them."""
        expense, wrote = self.expense_id, self.wrote or {}
        now, alone = self._now(), self._untouched()
        changed = {k: v for k, v in values.items() if k in wrote and v != wrote[k]}
        mine = {k: v for k, v in changed.items() if now[k] == wrote[k]}
        amounts = {"total_amount_currency", "currency_id"}
        if expense.total_amount != wrote.get("total_amount"):
            # A rate of a person's own stays, and so does the amount with it.
            mine = {k: v for k, v in mine.items() if k not in amounts}
        if expense.state not in EDITABLE:
            mine = {}
        if mine.keys() & {*amounts, "date"}:
            # Written along, it makes Odoo convert anew: else what is paid back
            # in the company's currency stays what it was.
            mine = {"currency_id": now["currency_id"], **mine}
        if mine:
            expense.write(mine)
        self._remember(mine, untouched=alone)
        return [
            expense._fields[k]._description_string(self.env)
            for k, v in changed.items()
            if k not in mine and now[k] != v
        ]

    def _remember(self, values: Json, untouched: bool = True) -> None:
        """What was written, as Odoo has it, which may round it."""
        now = self._now()
        keys = {*values, "total_amount"} if "currency_id" in values else values
        self.wrote = {**(self.wrote or {}), **{k: now[k] for k in keys}}
        if untouched:
            self.stamp = self.file_id._stamp(self.expense_id)

    def _now(self) -> Json:
        expense = self.expense_id
        return {
            "name": expense.name or False,
            "date": fields.Date.to_string(expense.date) or False,
            "currency_id": expense.currency_id.id,
            "total_amount_currency": expense.total_amount_currency,
            "employee_id": expense.employee_id.id,
            "total_amount": expense.total_amount,
        }

    def _say(self, one: Json, left: list[str], why: str) -> None:
        """Whose it is and whether it is approved, in a note, once each time it
        is something else. Approving here stays Odoo's people's."""
        said = self.file_id._expense_words(one)
        named = one.get("currency")
        if named and not self.env["res.currency"].search([("name", "=", named)]):
            said += " " + self.env._(
                "%s isn't switched on in Odoo: look at the amount.", named
            )
        if left:
            said += " " + self.env._("Left as it is here: %s.", ", ".join(left))
        said = f"{said} {why}".strip()
        digest = hashlib.sha256(said.encode()).hexdigest()
        if digest != self.said:
            self.said = digest
            self.expense_id.message_post(body=said)

    # An expense that is there already, or not any more

    def _same_receipt(self, employee, alone: bool):
        """The expense somebody made of the same receipt already."""
        files = self.env["ir.attachment"].search(
            [
                ("res_model", "=", "hr.expense"),
                ("res_field", "=", False),
                ("checksum", "=", self.file_id.sha1),
            ]
        )
        found = self.env["hr.expense"].browse([f.res_id for f in files]).exists()
        found = found.filtered(
            lambda e: (
                e.company_id == self.connection_id.company_id
                and e.split_expense_origin_id in (e.browse(), e)
            )
        )
        found -= self.search([("expense_id", "in", found.ids)]).expense_id
        theirs = found.filtered(lambda e: e.employee_id == employee)
        found = theirs[:1] or (found[:1] if alone else found.browse())
        if found:
            self.write({"expense_id": found.id, "made": True})
            self.file_id._is_on(found)
        return found

    def _read_anew(self, new: list[Json], alone: bool):
        """Read once more in Ocost, a document has another id and is the same
        expense. Returns the lines that are none any more."""
        left = self
        for one in new:
            person = (one.get("person") or {}).get("id")
            theirs = left.filtered(lambda r, p=person: r.made and r.person == p)[:1]
            if not theirs and alone and len(self) == 1:
                theirs = left.filtered("made")
            theirs.document_id = one["document_id"]
            left -= theirs
        return left

    def _joins(self, whole, one: Json) -> None:
        """The receipt of an invoice that came later, or a credit note's: one
        purchase, so one expense, the one somebody worked on."""
        if not self or self == whole:
            return
        mine = self.expense_id
        if mine and not self._untouched() and whole.expense_id and whole._untouched():
            whole._take_away()
        if not whole.expense_id and self.made:
            again = whole.file_id
            whole.unlink()
            self.document_id = one["part_of"]
            again.expense_due = True
            again._again()
        elif not mine or self._untouched():
            if mine:
                self._take_away()
            self.unlink()
        elif self.said != "twice":
            self.said = "twice"
            mine.message_post(
                body=self.env._(
                    "Ocost says this is one purchase with %s. Only one of the two "
                    "is to be paid back.",
                    whole.expense_id.display_name,
                )
            )

    def _untouched(self) -> bool:
        return self.expense_id.state == "draft" and self.file_id._untouched(
            self.expense_id, self.stamp
        )

    def _take_away(self) -> None:
        """The draft goes, its receipt stays (`hr.expense.unlink`)."""
        self.expense_id.unlink()
        self.write({"expense_id": False, "made": False, "wrote": False, "said": False})

    def _no_longer(self) -> None:
        """No expense in Ocost any more: a draft nobody touched goes, any other
        stays, and says so."""
        for line in self:
            if line.made and not line.expense_id:
                continue  # Deleted here: remembered, should Ocost change again.
            if line.expense_id and not line._untouched():
                if line.said != "gone":
                    line.said = "gone"
                    line.expense_id.message_post(
                        body=self.env._("Ocost says this is nobody's expense.")
                    )
                continue
            if line.expense_id:
                line._take_away()
            line.unlink()

    @api.model
    def _employees_came(self) -> None:
        """Those that waited for an employee with their address."""
        for line in self.search([("email", "!=", False), ("expense_id", "=", False)]):
            if line._employee(line.email or None, None)[0]:
                line.email = False
                line.file_id.expense_due = True
                line.file_id._again()

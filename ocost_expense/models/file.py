from typing import Literal

from odoo import api, fields, models

from odoo.addons.ocost.client import Json


class OcostFile(models.Model):
    _inherit = "ocost.file"

    expense_ids = fields.One2many("ocost.expense", "file_id")

    @api.model
    def _bring_all(self):
        self.env["ocost.expense"]._employees_came()
        return super()._bring_all()

    def _expense_open(self) -> bool:
        lines = self.expense_ids
        waits = self.expense == "yes" and not self._on_record()
        waits = waits and not any(lines.mapped("made"))
        return waits or any(e.state == "draft" for e in lines.expense_id)

    def _expenses(self, found: list[Json]) -> str | Literal[False]:
        """Each becomes a draft expense of whose it is; one that only belongs
        to another lies with that one."""
        lines = self.env["ocost.expense"].search(
            [
                ("connection_id", "=", self.connection_id.id),
                "|",
                ("file_id", "in", (self | self._alike()).ids),
                ("document_id", "in", [one["document_id"] for one in found]),
            ]
        )
        by_document = {line.document_id: line for line in lines}
        said = {one["document_id"] for one in found if not one.get("part_of")}
        gone = lines.filtered(lambda line: line.document_id not in said)
        gone._no_longer()
        if self._entry().expense_ids:
            return False  # The expense's own entry in the books, with its copy.
        if not found:
            # Asked, or nobody's; an expense there was has said so itself.
            return False if gone.exists() else super()._expenses(found)
        bill = (self | self._alike()).filtered(
            lambda r: r._entry() and not r._entry().expense_ids
        )
        if bill and not lines.exists().expense_id:
            # Somebody keeps it as a bill: an expense beside it would be a
            # second payment.
            why = super()._expenses(found)
            if self in bill:
                return why
            where = bill[0]._entry().display_name
            return self.env._("Its bill was there already: %s.", where)
        why = []
        for one in found:
            if one.get("part_of"):
                self._beside(one["part_of"])
                continue
            line = by_document.get(one["document_id"]) or lines.create(
                {
                    "file_id": self.id,
                    "connection_id": self.connection_id.id,
                    "document_id": one["document_id"],
                }
            )
            why.append(line._hold(one, alone=len(said) == 1))
        return " ".join(x for x in why if x) or False

    def _entry(self):
        """The entry in the books the file hangs on, if it does."""
        found = self.res_model == "account.move" and self.res_id
        return self.env["account.move"].browse(found or ()).exists()

    def _beside(self, document_id: str) -> None:
        """A credit note or the receipt of an invoice: with its expense."""
        line = self.env["ocost.expense"].search(
            [
                ("connection_id", "=", self.connection_id.id),
                ("document_id", "=", document_id),
            ]
        )
        if line.expense_id and line.file_id != self and self._to_move():
            self._hang_on(line.expense_id)

    def _to_move(self) -> bool:
        """Whether it lies where Ocost put it, in a folder and on no record."""
        return (
            self.direction == "in"
            and not self._on_record()
            and self._lies_in(self.put_in_id)
        )

    def _hang_on(self, expense):
        """The file on an expense: itself, or a copy where a person put it."""
        former = self.env["ir.attachment"].browse(self.attachment)
        attachment = self._attach(expense, former._ocost_bytes())
        if self._to_move():
            self._now_with(attachment)
        return attachment

    def _is_on(self, expense) -> None:
        """An expense has this receipt already: ours in the folder goes."""
        there = expense.attachment_ids.filtered(lambda a: a.checksum == self.sha1)[:1]
        if self._to_move() and there:
            self._now_with(there)

    def _now_with(self, attachment) -> None:
        former = self.env["ir.attachment"].browse(self.attachment)
        self.aside = False
        self._hangs(attachment)
        self._drop(former)
        self._also_in_folder(attachment)

    def _records(self, rows) -> list[Json]:
        records = {one["ref"]: one for one in super()._records(rows)}
        for expense in (self | rows).expense_ids.expense_id._ocost_parts():
            one = expense._ocost_record()
            records[one["ref"]] = one
        # The expenses first: Ocost keeps twenty.
        order = sorted(records, key=lambda r: (not r.startswith("hr.expense,"), r))
        return [records[ref] for ref in order][:20]

    def _withdraw(self, gone: bool = True) -> None:
        """Its expense still stands: taking the file off it deletes nothing."""
        return super()._withdraw(gone=gone and not self.expense_ids.expense_id)

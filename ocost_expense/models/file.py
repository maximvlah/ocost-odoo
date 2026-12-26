from typing import Literal

from odoo import api, fields, models

from odoo.addons.ocost.client import Json, OcostError


class OcostFile(models.Model):
    _inherit = "ocost.file"

    expense_ids = fields.One2many("ocost.expense", "file_id")

    @api.model
    def _bring_all(self):
        self.env["ocost.expense"]._employees_came()
        return super()._bring_all()

    def _expense_open(self) -> bool:
        lines = self.expense_ids
        if lines.expense_id:
            return any(e.state == "draft" for e in lines.expense_id)
        if self.expense != "yes" or any(lines.mapped("made")):
            return False
        # Waits, or beside a bill that is no booking yet or no more.
        return not self._on_record() or self._entry().state in ("draft", "cancel")

    def _stands(self) -> bool:
        return bool(self.expense_ids.expense_id)

    def _expenses(self, found: list[Json]) -> str | Literal[False]:
        """Each becomes a draft expense of whose it is; one that only belongs
        to another lies with that one."""
        mine, Line = self | self._alike(), self.env["ocost.expense"]
        if self._entry().expense_ids:
            return False  # The expense's own entry in the books, with its copy.
        for one in found:
            if one.get("part_of"):
                self._line(one["document_id"])._joins(self._line(one["part_of"]), one)
        whole = {one["document_id"]: one for one in found if not one.get("part_of")}
        parts = [one["document_id"] for one in found if one.get("part_of")]
        lines = Line.search([("file_id", "in", mine.ids)])
        gone = lines.filtered(lambda r: r.document_id not in [*whole, *parts])
        gone = gone._read_anew(
            [one for i, one in whole.items() if not self._line(i)], len(whole) == 1
        )
        gone._no_longer()
        if not found:
            # Asked, or nobody's; an expense there was has said so itself.
            kept = gone.exists().expense_id
            return False if kept else super()._expenses(found)
        lines = Line.browse().union(*(self._line(i) for i in whole))
        if not lines.expense_id:
            if len(whole) == 1 and not any(lines.mapped("made")):
                self._to_typed_bill()
            bills = mine._bills_kept()
            if bills:
                # An expense beside a bill would be a second payment: the bill
                # says whose money it was.
                why = super()._expenses(found)
                where = bills[0]._entry().display_name
                there = self.env._("Its bill was there already: %s.", where)
                return why if self in bills else there
        why = []
        for document_id, one in whole.items():
            line = self._line(document_id) or Line.create(
                {
                    "file_id": self.id,
                    "connection_id": self.connection_id.id,
                    "document_id": document_id,
                }
            )
            if line.file_id not in mine:  # It was the receipt's, and is now ours.
                line.file_id = self
                if line.expense_id and self._to_move():
                    self._hang_on(line.expense_id)
            why.append(line._hold(one, alone=len(whole) == 1))
        for one in found:
            if one.get("part_of"):
                self._beside(one["part_of"])
        return " ".join(x for x in why if x) or False

    def _bills_kept(self):
        """Those of these files somebody keeps on a bill."""
        return self.filtered(
            lambda r: (
                r._entry()
                and not r._entry().expense_ids
                and r._entry().state != "cancel"
            )
        )

    def _to_typed_bill(self) -> None:
        """A bill somebody typed, by its supplier, number and year, gets the
        file, as any invoice's does."""
        if not self._to_move():
            return
        try:
            document = self.connection_id._client().document(self.ocost_id)
        except OcostError as e:
            if e.status not in (403, 404, 409):
                raise
            return
        day = fields.Date.to_date(self._sure(document, "issue_date"))
        number, supplier = self._sure(document, "number"), self._supplier(document)
        bill = self._bill_there("in_invoice", supplier, number, day)
        if bill:
            former = self.env["ir.attachment"].browse(self.attachment)
            self._now_with(self._attach(bill, former._ocost_bytes()))

    def _line(self, document_id: str):
        return self.env["ocost.expense"].search(
            [
                ("connection_id", "=", self.connection_id.id),
                ("document_id", "=", document_id),
            ]
        )

    def _entry(self):
        """The entry in the books the file hangs on, if it does."""
        found = self.res_model == "account.move" and self.res_id
        return self.env["account.move"].browse(found or ()).exists()

    def _beside(self, document_id: str) -> None:
        """A credit note or the receipt of an invoice: with its expense."""
        line = self._line(document_id)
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
        return super()._withdraw(gone=gone and not self._stands())

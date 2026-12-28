import hashlib

from odoo import api, fields, models
from odoo.tools import float_repr

from ..client import MAX_BYTES, Json
from .scope import KINDS, MOVES

READS = (
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
    "image/webp",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/xml",
    "text/xml",
)
# An image smaller than this is a mail signature's logo, not a document.
MIN_IMAGE = 4096
WATCHED = {"name", "res_model", "res_id", "res_field", "type", "raw", "datas"}
WATCHED |= {"db_datas", "company_id"}
# What a record is called by, whose it is, and whether it is shared.
NAMED_BY = {"name", "active", "partner_id", "company_id"}
NAMED_BY |= {"folder_id", "owner_id", "project_id", "category"}
# What Odoo's books say of a bill, which holds in Ocost too.
BOOKED = {"state", "payment_state", "ref", "invoice_date", "invoice_date_due"}
BOOKED |= {"amount_untaxed", "amount_tax", "amount_total", "currency_id"}


class Base(models.AbstractModel):
    _inherit = "base"

    def _write_multi(self, vals_list):
        """A record renamed, archived, posted or given another partner: its
        files say so in Ocost. Here because a computed name (a bill's number)
        never passes `write`."""
        res = super()._write_multi(vals_list)
        if (
            self
            and self.pool.ready
            and self.env["ocost.connection"]._running()
            and self._name in self.env["ocost.scope"]._enabled()
        ):
            named = NAMED_BY | {self._rec_name}
            if self._name == "account.move":
                named |= BOOKED
            changed = zip(self._ids, vals_list, strict=True)
            ids = [i for i, vals in changed if named & vals.keys()]
            if ids:
                self.env["ocost.outbox"]._note_records(self._name, ids)
        return res

    def _ocost_shared(self) -> bool:
        """Whether the record is the business's, not one person's own."""
        self.ensure_one()
        if self._name == "project.task":
            return bool(self.project_id)
        if self._name == "knowledge.article":
            return self.category == "workspace"
        if self._name in ("account.move", "account.payment"):
            return not self._ocost_of_expense()
        return True

    def _ocost_of_expense(self) -> bool:
        """Whether an entry was made of somebody's expense: Odoo copies the
        person's receipts onto it, and those are never ours to send."""
        if "hr.expense" not in self.env:
            return False
        entry = self.sudo()  # only whether there is one
        if entry.expense_sheet_id:
            return True
        # Cancelled or reversed, its lines still say which expenses they are of.
        if self._name == "account.move" and entry.line_ids.expense_id:
            return True
        if self._name == "account.move" and entry.move_type not in (
            "entry",
            "in_receipt",
        ):
            return False
        # Cancelled or reversed, the entry has lost its expense; its copies stay.
        files = entry.env["ir.attachment"]
        mine = files.search([("res_model", "=", self._name), ("res_id", "=", self.id)])
        receipt: list = [("res_model", "=", "hr.expense"), ("res_id", ">", 0)]
        receipt.append(("checksum", "in", mine.mapped("checksum")))
        return bool(files.search_count(receipt, limit=1))

    def _ocost_there(self) -> bool:
        """Whether the record is there, and not in an app's trash."""
        return True

    def _ocost_record(self) -> Json:
        """The record as Ocost keeps it beside a file."""
        self.ensure_one()
        kind = KINDS.get(self._name, "other")
        if self._name == "account.move":
            kind = MOVES.get(self.move_type, "other")
        elif self._name == "stock.picking":
            kind = {"incoming": "receipt", "outgoing": "delivery"}.get(
                self.picking_type_code, "other"
            )
        record = {
            "ref": f"{self._name},{self.id}",
            "name": (self.display_name or "").strip()[:200] or self._name,
            "kind": kind,
        }
        if self._name == "account.move" and self.move_type in MOVES:
            record["facts"] = self._ocost_facts()
        partner = self._ocost_partner()
        if partner:
            record["partner"] = {
                "name": (partner.display_name or "").strip()[:200] or "-",
                "ref": f"res.partner,{partner.id}",
                "vat_id": (partner.vat or "")[:32] or None,
            }
        return record

    def _ocost_facts(self) -> Json:
        """The bill as Odoo has it: that is what counts."""
        # Credited in full, there is nothing left to pay either.
        paid = {"paid": "yes", "in_payment": "yes", "reversed": "yes"}
        paid["partial"] = "partly"
        day, places = fields.Date.to_string, self.currency_id.decimal_places
        facts = {
            "state": {"posted": "posted", "cancel": "cancelled"}.get(
                self.state, "draft"
            ),
            "number": self.name if self.state == "posted" else None,
            "reference": self.ref or None,
            "date": day(self.invoice_date) or None,
            "due_date": day(self.invoice_date_due) or None,
            "currency": self.currency_id.name,
            "paid": paid.get(self.payment_state, "no"),
        }
        # A draft without lines says nothing of its amounts, least of all 0.
        if self.state == "posted" or self.amount_total:
            facts |= {
                "net": float_repr(self.amount_untaxed, places),
                "tax": float_repr(self.amount_tax, places),
                "gross": float_repr(self.amount_total, places),
            }
        return facts

    def _ocost_partner(self):
        if self._name == "res.partner":
            return self
        field = self._fields.get("partner_id")
        if field is not None and field.comodel_name == "res.partner":
            return self.partner_id
        return self.env["res.partner"]


class IrAttachment(models.Model):
    _inherit = "ir.attachment"

    def _ocost_business(self) -> list[int]:
        """Those of these files that hang on a record whose files go over."""
        if not self.pool.ready or not self.env["ocost.connection"]._running():
            return []
        enabled = self.env["ocost.scope"]._enabled()
        # sudo: only where the file hangs, to note that it changed.
        return [
            a.id
            for a in self.sudo()
            if a.res_model in enabled and not a.res_field and a.type == "binary"
        ]

    @api.model_create_multi
    def create(self, vals_list):
        attachments = super().create(vals_list)
        self.env["ocost.outbox"]._note(attachments._ocost_business())
        return attachments

    def write(self, vals):
        if not WATCHED & vals.keys():
            return super().write(vals)
        before = self._ocost_business()
        res = super().write(vals)
        self.env["ocost.outbox"]._note({*before, *self._ocost_business()})
        return res

    def unlink(self):
        gone = self._ocost_business()
        res = super().unlink()
        self.env["ocost.outbox"]._note(gone)
        return res

    def _ocost_domain(self) -> list:
        """What Ocost reads, as a domain: nothing else is ever looked at."""
        return [
            ("type", "=", "binary"),
            ("res_field", "=", False),
            ("res_model", "in", list(self.env["ocost.scope"]._enabled())),
            ("res_id", ">", 0),
            ("mimetype", "in", READS),
            ("file_size", ">", 0),
            ("file_size", "<=", MAX_BYTES),
            "|",
            ("file_size", ">=", MIN_IMAGE),
            ("mimetype", "not like", "image/%"),
        ]

    def _ocost_parent(self):
        """The record the file hangs on, or None."""
        self.ensure_one()
        if not self.res_id or self.res_model not in self.env:
            return None
        return self.env[self.res_model].browse(self.res_id).exists() or None

    def _ocost_connection(self):
        """The connection this file goes over, by the company of its record;
        empty when it goes nowhere. Decided anew each time it is sent."""
        self.ensure_one()
        none = self.env["ocost.connection"]
        record = self.exists() and self._ocost_parent()
        if not record or not record._ocost_there():
            return none
        # What came from Ocost stays known there wherever a person puts it.
        if not self._ocost_brought() and not (
            self.filtered_domain(self._ocost_domain()) and record._ocost_shared()
        ):
            return none
        field = record._fields.get("company_id")
        company = self.company_id
        if field is not None and field.comodel_name == "res.company":
            company = record.company_id or company
        return none._for_company(company)

    def _ocost_brought(self) -> bool:
        # sudo: whether Ocost sent it, asked while a person's change is noted.
        rows = self.env["ocost.file"].sudo()
        return bool(
            rows.search_count(
                [("attachment", "=", self.id), ("direction", "=", "in")], limit=1
            )
        )

    def _ocost_bytes(self) -> bytes:
        self.ensure_one()
        return self.raw or b""

    def _ocost_sha256(self) -> str:
        return hashlib.sha256(self._ocost_bytes()).hexdigest()

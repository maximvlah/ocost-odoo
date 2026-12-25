import hashlib

from odoo import api, models

from ..client import MAX_BYTES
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
WATCHED = {"name", "res_model", "res_id", "res_field", "type", "raw"}
WATCHED |= {"db_datas", "company_id"}
# What a record is called by, whose it is, and whether it is shared.
NAMED_BY = {"name", "active", "partner_id", "company_id"}
NAMED_BY |= {"folder_id", "owner_id", "project_id", "category"}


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
            changed = zip(self._ids, vals_list, strict=True)
            ids = [i for i, vals in changed if named & vals.keys()]
            if ids:
                self.env["ocost.outbox"]._note_records(self._name, ids)
        return res

    def _ocost_shared(self):
        """Whether the record is the business's, not one person's own."""
        self.ensure_one()
        if self._name == "project.task":
            return bool(self.project_id)
        if self._name == "knowledge.article":
            return self.category == "workspace"
        return True

    def _ocost_record(self):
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
        partner = self._ocost_partner()
        if partner:
            record["partner"] = {
                "name": (partner.display_name or "").strip()[:200] or "-",
                "ref": f"res.partner,{partner.id}",
                "vat_id": (partner.vat or "")[:32] or None,
            }
        return record

    def _ocost_partner(self):
        if self._name == "res.partner":
            return self
        field = self._fields.get("partner_id")
        if field is not None and field.comodel_name == "res.partner":
            return self.partner_id
        return self.env["res.partner"]


class IrAttachment(models.Model):
    _inherit = "ir.attachment"

    def _ocost_business(self):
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

    def _ocost_domain(self):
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
        if not self.exists() or not self.filtered_domain(self._ocost_domain()):
            return none
        record = self._ocost_parent()
        if record is None or not record._ocost_shared():
            return none
        field = record._fields.get("company_id")
        company = self.company_id
        if field is not None and field.comodel_name == "res.company":
            company = record.company_id or company
        return none._for_company(company)

    def _ocost_bytes(self):
        self.ensure_one()
        return self.raw.content if self.raw else b""

    def _ocost_sha256(self):
        return hashlib.sha256(self._ocost_bytes()).hexdigest()

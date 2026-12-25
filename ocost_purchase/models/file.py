from odoo import models

from odoo.addons.ocost.client import Json


class OcostFile(models.Model):
    _inherit = "ocost.file"

    def _place(self, document: Json, content: bytes):
        """A delivery note goes on its receipt and a confirmation on its
        order, by the numbers printed on them; else where any file goes."""
        kind, record = document.get("kind"), None
        if kind == "delivery_note":
            record = self._receipt(document)
        elif kind == "order_confirmation":
            record = self._named(document, ("purchase.order",)) or self._order_named(
                document
            )
        if record:
            return self._attach(record, content)
        return super()._place(document, content)

    def _receipt(self, document: Json):
        record = self._named(document, ("stock.picking", "purchase.order"))
        if record is None:
            record = self._order_named(document)
        if not record or record._name != "purchase.order":
            return record
        receipts = record.picking_ids.filtered(
            lambda p: p.picking_type_code == "incoming" and p.state != "cancel"
        )
        coming = receipts.filtered(lambda p: p.state != "done")
        for one in (coming, receipts):
            if len(one) == 1:
                return one
        return record

    def _order_named(self, document: Json):
        """The one order whose exact number the document prints: Ocost knows
        only those that had a file."""
        numbers = {document.get("order_reference")}
        numbers |= set(document.get("order_references") or [])
        orders = self.env["purchase.order"].search(
            [
                ("name", "in", [n.strip() for n in numbers if n]),
                ("company_id", "=", self.company_id.id),
                ("state", "!=", "cancel"),
            ]
        )
        vat = (document.get("seller") or {}).get("vat_id")
        if len(orders) != 1:
            return None
        known = orders.partner_id.commercial_partner_id.vat
        # Two suppliers may count their orders alike.
        if vat and known and "".join(vat.split()).upper() != known.upper():
            return None
        return orders

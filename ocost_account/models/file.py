from odoo import fields, models

from odoo.addons.ocost.client import Json

BILLS = {
    "invoice": "in_invoice",
    "invoice_correction": "in_invoice",
    "credit_note": "in_refund",
}
SURE = ("checked", "read")


class OcostFile(models.Model):
    _inherit = "ocost.file"

    def _place(self, document: Json, content: bytes):
        """A supplier's invoice becomes a draft bill with its file; it is
        never posted, and what isn't certain is left empty."""
        move_type = BILLS.get(document.get("kind"))
        if move_type and document.get("direction") == "incoming":
            journal = self.env["account.journal"].search(
                [("type", "=", "purchase"), ("company_id", "=", self.company_id.id)],
                limit=1,
            )
            if journal:
                move, new = self._bill(document, move_type)
                attachment = self._attach(move, content)
                if not move.message_main_attachment_id:
                    move.message_main_attachment_id = attachment
                self.made = new and self._stamp(move)
                return attachment
        return super()._place(document, content)

    def _take_back(self) -> None:
        """A draft bill of what somebody has paid already goes, unless anybody
        touched it: then it stays, and says so (`_expenses`)."""
        res = super()._take_back()
        if self.res_model != "account.move":
            return res
        move = self.env["account.move"].browse(self.res_id).exists()
        if (
            move.state == "draft"
            and not move.posted_before
            and not move.line_ids
            and self._untouched(move, self.made)
        ):
            self._back_in_folder()
            self.made = False
            move.unlink()
        return res

    def _sure(self, document: Json, path: str):
        """A value Ocost is certain of, by its own checks; else nothing."""
        value = document
        for key in path.split("."):
            value = (value or {}).get(key)
        source = (document.get("sources") or {}).get(path) or {}
        return value if source.get("confidence") in SURE else None

    def _bill(self, document: Json, move_type: str):
        """The bill, and whether it was made just now."""
        partner = self._supplier(document)
        ref = self._sure(document, "number")
        day = fields.Date.to_date(self._sure(document, "issue_date"))
        there = self._bill_there(move_type, partner, ref, day)
        if there:
            return there, False
        vals = {"move_type": move_type, "company_id": self.company_id.id}
        if partner:
            vals["partner_id"] = partner.id
        if ref:
            vals["ref"] = ref
        if day:
            vals["invoice_date"] = day
        due = self._sure(document, "due_date")
        if due:
            vals |= {"invoice_date_due": due, "invoice_payment_term_id": False}
        # Ocost doubts it aloud or not at all, and Odoo's own would be a guess.
        said = (document.get("sources") or {}).get("currency") or {}
        currency = said.get("confidence") != "doubt" and document.get("currency")
        other = currency
        currency = currency and self.env["res.currency"].search(
            [("name", "=", currency)], limit=1
        )
        if currency:
            vals["currency_id"] = currency.id
        move = self.env["account.move"].create(vals)
        seller = (document.get("seller") or {}).get("name")
        gross = (document.get("totals") or {}).get("gross")
        said = [seller, document.get("number")]
        if gross is not None:
            said.append(f"{gross} {document.get('currency') or ''}".strip())
        move.message_post(
            body=self.env._("From Ocost: %s", ", ".join(str(x) for x in said if x))
        )
        if other and not currency:
            move.message_post(
                body=self.env._(
                    "This document is in %s, which isn't switched on in Odoo. "
                    "The draft has your company's currency.",
                    other,
                )
            )
        return move, True

    def _bill_there(self, move_type: str, partner, ref: str, day):
        """The bill somebody made already, by its supplier, number and year:
        the file goes on it, no second draft. In doubt a draft is made, and
        Odoo's own duplicate warning says what a person should look at."""
        if not partner or not ref or not day:
            return None
        found = self.env["account.move"].search(
            [
                ("company_id", "=", self.company_id.id),
                ("move_type", "=", move_type),
                ("commercial_partner_id", "=", partner.commercial_partner_id.id),
                ("ref", "=", ref),
                ("state", "!=", "cancel"),
            ]
        )
        found = found.filtered(
            lambda m: m.invoice_date and m.invoice_date.year == day.year
        )
        return found if len(found) == 1 else None

    def _supplier(self, document: Json):
        """The partner with the seller's VAT ID, else with the account it asks
        to be paid into; never by a name."""
        Partner = self.env["res.partner"]
        mine = Partner._check_company_domain(self.company_id)
        seller, payment = document.get("seller") or {}, document.get("payment") or {}
        vat = "".join((seller.get("vat_id") or "").split()).upper()
        if vat and self._sure(document, "seller.vat_id"):
            found = Partner.search([("vat", "=ilike", vat), *mine])
            if len(found.commercial_partner_id) == 1:
                return found.commercial_partner_id
            if found:
                return Partner
        iban = "".join((payment.get("iban") or "").split()).upper()
        # A factor's or a payee's account says nothing of the seller.
        others = payment.get("assigned_to") or document.get("payee")
        if iban and not others and self._sure(document, "payment.iban"):
            banks = self.env["res.partner.bank"].search(
                [("sanitized_account_number", "=", iban)]
            )
            found = Partner.search([("bank_ids", "in", banks.ids), *mine])
            if len(found.commercial_partner_id) == 1:
                return found.commercial_partner_id
        return Partner

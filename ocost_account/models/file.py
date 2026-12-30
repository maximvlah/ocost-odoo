from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command

from odoo.addons.ocost.client import Json, OcostError

from .connection import numbers

BILLS = {
    "invoice": "in_invoice",
    "invoice_correction": "in_invoice",
    "credit_note": "in_refund",
}
INVOICES = {
    "invoice": "out_invoice",
    "invoice_correction": "out_invoice",
    "credit_note": "out_refund",
}
SURE = ("checked", "read")


class OcostFile(models.Model):
    _inherit = "ocost.file"

    bill_due = fields.Boolean(help="Perhaps a draft after all: asked at the next look.")
    billed = fields.Boolean(help="Became a draft from a folder once, and never twice.")

    @api.model_create_multi
    def create(self, vals_list):
        rows = super().create(vals_list)
        rows.filtered("old")._ask_for_drafts()
        return rows

    def _ask_for_drafts(self) -> None:
        """What only lies in a folder so far may become a draft, as the
        connection's settings are now."""
        rows = self.filtered(
            lambda r: (
                r.direction == "in"
                and (r.kind or "invoice") in BILLS  # not always said at first
                and not r.billed
                and (r.connection_id.bills_since or r.connection_id.customer_invoices)
            )
        )
        rows.write({"bill_due": True})
        rows._again()

    def _reconcile(self, spent=None):
        if self.bill_due and self.attachment:
            self._to_draft()
        return super()._reconcile(spent)

    def _to_draft(self) -> None:
        """An invoice out of its folder onto a draft of its own, or onto the
        one somebody made already. Once: a draft deleted later stays deleted."""
        self.bill_due = False
        if (
            not self._to_move()
            or self._lies_closed()
            or (self.kind and self.kind not in BILLS)
            or self.expense
            or self.withdrawn
            or self.forgotten
            or self.deletion_waits
        ):
            return
        try:
            document = self.connection_id._client().document(self.ocost_id)
        except OcostError as e:
            if e.kind == "waits" or e.status not in (403, 404, 409):
                raise
            return
        if not self._wanted(document):
            return
        place = self._as_odoo()
        content = self.env["ir.attachment"].browse(self.attachment)._ocost_bytes()
        self.kind = document.get("kind") or self.kind
        place._now_with(place._place(document, content))
        self.billed = True

    def _wanted(self, document: Json) -> bool:
        """Whether the settings ask for a draft of this one from a folder."""
        if not self._move_type(document) or document.get("possible_duplicate_of"):
            return False
        since = self.connection_id.bills_since
        if not since:
            return document.get("direction") == "outgoing" and not self.old
        day = fields.Date.to_date(self._told(document, "issue_date"))
        return bool(day and day >= since)

    def _move_type(self, document: Json) -> str | None:
        """What a document is in the books, if this company keeps such."""
        kinds, journal = BILLS, "purchase"
        if document.get("direction") == "outgoing":
            if not self.connection_id.customer_invoices:
                return None
            kinds, journal = INVOICES, "sale"
        elif document.get("direction") != "incoming":
            return None
        there = self.env["account.journal"].search_count(
            [("type", "=", journal), ("company_id", "=", self.company_id.id)], limit=1
        )
        return kinds.get(document.get("kind")) if there else None

    def _place(self, document: Json, content: bytes):
        """An invoice becomes a draft with its file; it is never posted, and
        what isn't certain is left empty."""
        move_type = self._move_type(document)
        if not move_type:
            return super()._place(document, content)
        move, new = self._bill(document, move_type)
        attachment = self._attach(move, content)
        if not move.message_main_attachment_id:
            move.message_main_attachment_id = attachment
        if new:
            self._fill(move, document)
        self.made = new and self._stamp(move)
        return attachment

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
            and self._untouched(move, self.made)
        ):
            self._back_in_folder()
            self.made = False
            move.unlink()
        return res

    @api.model
    def _stamp(self, record) -> str:
        """And of an invoice its lines, which may be changed on their own."""
        stamp = super()._stamp(record)
        if record._name != "account.move" or not record.line_ids:
            return stamp
        lines = record.line_ids
        lines.flush_recordset()
        lines.invalidate_recordset(["write_date"])
        return f"{stamp} {len(lines)} {max(lines.mapped('write_date'))}"

    def _sure(self, document: Json, path: str):
        """A value Ocost is certain of, by its own checks; else nothing."""
        value = document
        for key in path.split("."):
            value = (value or {}).get(key)
        source = (document.get("sources") or {}).get(path) or {}
        return value if source.get("confidence") in SURE else None

    def _told(self, document: Json, path: str):
        """A value Ocost doesn't doubt aloud."""
        value = document
        for key in path.split("."):
            value = (value or {}).get(key)
        source = (document.get("sources") or {}).get(path) or {}
        return None if source.get("confidence") == "doubt" else value

    def _bill(self, document: Json, move_type: str):
        """The bill, and whether it was made just now."""
        ours = move_type in INVOICES.values()
        other_side = "buyer" if ours else "seller"
        if ours:
            partner = self._one(self._partners(document, other_side))
        else:
            partner = self._supplier(document)
        partner = partner or self._new_partner(document, other_side)
        ref = self._sure(document, "number")
        day = fields.Date.to_date(self._sure(document, "issue_date"))
        if ours:
            there = self._invoice_there(move_type, ref)
        else:
            there = self._bill_there(move_type, partner, ref, day)
        if there:
            return there, False
        vals = {"move_type": move_type, "company_id": self.company_id.id}
        if partner:
            vals["partner_id"] = partner.id
        if ref:
            # Our own number is the invoice's: Odoo then gives it no other.
            vals["name" if ours else "ref"] = ref
        if day:
            vals["invoice_date"] = day
        due = self._sure(document, "due_date")
        if due:
            vals |= {"invoice_date_due": due, "invoice_payment_term_id": False}
        # Ocost doubts it aloud or not at all, and Odoo's own would be a guess.
        other = currency = self._told(document, "currency")
        currency = currency and self.env["res.currency"].search(
            [("name", "=", currency)], limit=1
        )
        if currency:
            vals["currency_id"] = currency.id
        move = self.env["account.move"].create(vals)
        name = (document.get(other_side) or {}).get("name")
        gross = (document.get("totals") or {}).get("gross")
        said = [name, document.get("number")]
        if gross is not None:
            said.append(f"{gross} {document.get('currency') or ''}".strip())
        move.message_post(
            body=self.env._("From Ocost: %s", ", ".join(str(x) for x in said if x))
        )
        if currency and self._no_rate(currency):
            move.message_post(
                body=self.env._(
                    "Odoo has no exchange rate for %s, so it counts one for one. "
                    "Add the rate before you confirm.",
                    currency.name,
                )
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

    def _no_rate(self, currency) -> bool:
        """Whether Odoo would take one of this currency for one of its own."""
        company = self.company_id
        return currency != company.currency_id and not self.env[
            "res.currency.rate"
        ].search_count(
            [
                ("currency_id", "=", currency.id),
                ("company_id", "in", (False, company.root_id.id)),
            ],
            limit=1,
        )

    def _invoice_there(self, move_type: str, ref: str):
        """The customer invoice of this number, however it came into Odoo."""
        if not ref:
            return None
        found = self.env["account.move"].search(
            [
                ("company_id", "=", self.company_id.id),
                ("move_type", "=", move_type),
                ("name", "=", ref),
                ("state", "!=", "cancel"),
            ]
        )
        return found if len(found) == 1 else None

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
        """The partner with the seller's VAT ID or company number, else with the
        account it asks to be paid into; never by a name."""
        Partner = self.env["res.partner"]
        payment = document.get("payment") or {}
        known = self._partners(document, "seller")
        if known:
            return self._one(known)
        iban = "".join((payment.get("iban") or "").split()).upper()
        # A factor's or a payee's account says nothing of the seller.
        others = payment.get("assigned_to") or document.get("payee")
        if iban and not others and self._sure(document, "payment.iban"):
            banks = self.env["res.partner.bank"].search(
                [("sanitized_acc_number", "=", iban)]
            )
            mine = Partner._check_company_domain(self.company_id)
            found = Partner.search([("bank_ids", "in", banks.ids), *mine])
            if len(found.commercial_partner_id) == 1:
                return found.commercial_partner_id
        return Partner

    def _party(self, document: Json, side: str) -> Json:
        """The seller or the buyer, with a VAT ID only once Ocost is certain."""
        vat = self._sure(document, f"{side}.vat_id")
        return {**(document.get(side) or {}), "vat_id": vat}

    def _partners(self, document: Json, side: str):
        return self.connection_id._partners(self._party(document, side))

    def _one(self, partners):
        found = partners.commercial_partner_id
        return found if len(found) == 1 else found.browse()

    def _new_partner(self, document: Json, side: str):
        """A supplier or customer Odoo doesn't have yet, if the settings say
        so: only with a VAT ID or a company number, which finds it again."""
        Partner = self.env["res.partner"]
        party = self._party(document, side)
        vat = "".join((party["vat_id"] or "").split()).upper()
        land, number = next(iter(numbers(party)), (vat[:2], False))
        name = self._told(document, f"{side}.name")
        if not (self.connection_id.make_partners and (vat or number) and name):
            return Partner
        us = self.company_id
        own = "".join((us.vat or "").split()).upper()
        if (vat and vat == own) or (number and number == us.company_registry):
            return Partner
        # One in the archive was put there by somebody.
        if self.with_context(active_test=False)._partners(document, side):
            return Partner
        address = party.get("address") or {}
        # A number is looked for in its own country (`_partners`).
        code = land if number else address.get("country") or land
        country = self.env["res.country"].search([("code", "=", code)], limit=1)
        try:
            with self.env.cr.savepoint():
                partner = Partner.create(
                    {
                        "name": name,
                        "vat": vat or False,
                        "company_registry": number,
                        "is_company": True,
                        "company_id": us.id,
                        "street": address.get("street"),
                        "zip": address.get("postal_code"),
                        "city": address.get("city"),
                        "country_id": country.id,
                        # What Odoo's lists of suppliers and customers go by.
                        f"{'supplier' if side == 'seller' else 'customer'}_rank": 1,
                    }
                )
        except ValidationError:
            return Partner  # Odoo checks a VAT ID too, and doesn't take this one.
        self.connection_id.logos_at = False  # Its logo comes with the next look.
        return partner

    def _fill(self, move, document: Json) -> None:
        """A draft's lines, one for each rate of VAT, that come to the
        document's sum. A tax that isn't certain is left out, and it says so."""
        gross = (document.get("totals") or {}).get("gross")
        if gross is None or move.currency_id.name != self._told(document, "currency"):
            return
        # A credit note may print its sums with a minus; Odoo's never have one.
        sign = -1 if gross < 0 and move.move_type in ("in_refund", "out_refund") else 1
        gross *= sign
        name = ", ".join(
            x
            for x in (
                (document.get("seller") or {}).get("name"),
                document.get("number"),
            )
            if x
        )
        lines, untaxed = [], False
        for group in document.get("vat_breakdown") or []:
            tax = self._tax(move, group)
            untaxed |= not tax
            lines.append(
                Command.create(
                    {
                        "name": name,
                        "price_unit": sign * group["taxable_amount"],
                        "tax_ids": [Command.set(tax.ids)],
                    }
                )
            )
        move.invoice_line_ids = lines
        off = gross - move.amount_total
        taxes = move.line_ids.filtered("tax_line_id")
        # Ocost has the document's own VAT, which rounds as the supplier does.
        if taxes and abs(off) < 0.05 and not move.currency_id.is_zero(off):
            taxes[0].amount_currency += off * move.direction_sign
        if move.currency_id.compare_amounts(move.amount_total, gross):
            untaxed = True
            line = {"name": name, "price_unit": gross, "tax_ids": [Command.clear()]}
            move.invoice_line_ids = [Command.clear(), Command.create(line)]
        if untaxed:
            move.message_post(
                body=self.env._("Please check the tax: Ocost left it out here.")
            )

    def _tax(self, move, group: Json):
        """The one tax of this rate an invoice with this partner can have."""
        Tax = self.env["account.tax"]
        if not group.get("rate"):
            return Tax
        position, sale = move.fiscal_position_id, move.is_sale_document()
        found = Tax.search(
            [
                *Tax._check_company_domain(self.company_id),
                ("type_tax_use", "=", "sale" if sale else "purchase"),
                ("amount_type", "=", "percent"),
                ("amount", "=", group["rate"]),
            ]
        )
        # Those a position puts in place of another are of that position alone.
        Lines = self.env["account.fiscal.position.tax"]
        elsewhere = Lines.search([("tax_dest_id", "in", found.ids)]).tax_dest_id
        company = self.company_id
        usual = company.account_sale_tax_id if sale else company.account_purchase_tax_id
        domestic = found & usual or found - elsewhere
        if position:
            found &= position.map_tax(domestic)
        else:
            found = domestic
        return found if len(found) == 1 else Tax

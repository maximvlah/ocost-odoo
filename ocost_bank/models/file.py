from odoo import api, models
from odoo.fields import Command

from odoo.addons.ocost.client import Json
from odoo.addons.ocost_account.models.file import BILLS


class AccountMove(models.Model):
    _inherit = "account.move"

    def _ocost_unpaid(self):
        return self.line_ids.filtered(
            lambda line: line.display_type == "payment_term" and not line.reconciled
        )


class OcostFile(models.Model):
    _inherit = "ocost.file"

    def _its_bill(self):
        ids = [row.res_id for row in self if row.res_model == "account.move"]
        return self.env["account.move"].browse(ids).exists()[:1].sudo(False)

    def _may_be_booked(self, move_type: str) -> bool:
        """Not a closed folder's file, nor somebody's expense, nor one that is
        in the books and paid."""
        if any(
            row.expense or row.res_model == "hr.expense" or row._lies_closed()
            for row in self
        ):
            return False
        move = self._its_bill().sudo()
        return not move or (
            move.move_type == move_type
            and move.state != "cancel"
            and bool(not move.invoice_line_ids or move._ocost_unpaid())
        )

    def _bill_for(self, payment, document: Json):
        """The bill of this file, for a payment a person chose it for."""
        payer = payment.partner_id
        if not payment._ocost_names((document.get("seller") or {}).get("name")):
            payer = payer.browse()
        place = self._as_odoo().with_context(ocost_supplier=payer.id)
        move = self._its_bill().sudo()
        if not move:
            content = self.env["ir.attachment"].browse(self.attachment)._ocost_bytes()
            move, _new = place._bill(document, BILLS[document["kind"]])
            attachment = place._attach(move, content)
            if not move.message_main_attachment_id:
                move.message_main_attachment_id = attachment
            if self._to_move():
                place._now_with(attachment)
        if move.state == "draft" and not move.invoice_line_ids:
            place._fill(move, document)
        return move.with_env(payment.env)

    def _supplier(self, document: Json):
        """The one on the payment, where the document has its name."""
        payer = self.env.context.get("ocost_supplier")
        return super()._supplier(document) or self.env["res.partner"].browse(
            payer or ()
        )

    def _fill(self, move, document: Json) -> None:
        """A draft's lines, one for each rate of VAT, that come to what was
        paid. A tax that isn't certain is left out, and it says so."""
        gross = document["totals"]["gross"]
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
                        "price_unit": group["taxable_amount"],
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
        """The one tax of this rate a bill of this supplier can have."""
        Tax = self.env["account.tax"]
        if not group.get("rate"):
            return Tax
        position = move.fiscal_position_id
        found = Tax.search(
            [
                *Tax._check_company_domain(self.company_id),
                ("type_tax_use", "=", "purchase"),
                ("amount_type", "=", "percent"),
                ("amount", "=", group["rate"]),
            ]
        )
        # Those a position puts in place of another are of that position alone.
        Lines = self.env["account.fiscal.position.tax"]
        elsewhere = Lines.search([("tax_dest_id", "in", found.ids)]).tax_dest_id
        own = found & self.company_id.account_purchase_tax_id
        domestic = own or found - elsewhere
        if position:
            found &= position.map_tax(domestic)
        else:
            found = domestic
        return found if len(found) == 1 else Tax


class OcostConnection(models.Model):
    _inherit = "ocost.connection"

    @api.model
    @api.readonly
    def search_info(self) -> Json:
        """And which kinds go on a payment, for who may put them there."""
        lines = self.env["account.bank.statement.line"]
        moves = self.env["account.move"]
        may = lines.has_access("write") and moves.has_access("create")
        return {**super().search_info(), "pays": [*BILLS] if may else []}

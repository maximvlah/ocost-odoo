from odoo import fields, models

SETTINGS = {"bills_since", "customer_invoices"}


class OcostConnection(models.Model):
    _inherit = "ocost.connection"

    bills_since = fields.Date(
        string="Older invoices from",
        help="Invoices that were in Ocost before you connected become drafts too, from "
        "this invoice date on. Empty: they stay in the folder.",
    )
    customer_invoices = fields.Boolean(
        help="Your invoices to customers become drafts too, with their own numbers. "
        "Otherwise they stay in the folder.",
    )
    make_partners = fields.Boolean(
        string="Add missing suppliers and customers",
        help="One that Odoo doesn't know is added when an invoice becomes a draft, "
        "found again by its VAT ID. Without a VAT ID the draft has none.",
    )

    def write(self, vals):
        res = super().write(vals)
        if SETTINGS & vals.keys():
            # sudo: the job's own lines; the write above checked the rights.
            rows = self.env["ocost.file"].sudo()
            rows.search([("connection_id", "in", self.ids)])._ask_for_drafts()
        return res

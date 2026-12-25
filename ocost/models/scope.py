import re

from odoo import api, fields, models
from odoo.exceptions import ValidationError

# What each record is to Ocost. The business apps Odoo ships: on from the
# start. Any other model is off until an administrator switches it on.
KINDS = {
    "account.asset": "other",
    "account.move": "bill",
    "account.payment": "other",
    "crm.lead": "other",
    "documents.document": "document",
    "fleet.vehicle": "other",
    "helpdesk.ticket": "other",
    "maintenance.equipment": "other",
    "maintenance.request": "other",
    "mrp.bom": "other",
    "mrp.production": "other",
    "product.product": "product",
    "product.template": "product",
    "project.project": "project",
    "project.task": "task",
    "purchase.order": "purchase_order",
    "purchase.requisition": "other",
    "quality.check": "other",
    "repair.order": "other",
    "res.partner": "partner",
    "sale.order": "sales_order",
    "stock.lot": "other",
    "stock.picking": "other",
}
MOVES = {
    "in_invoice": "bill",
    "in_receipt": "bill",
    "in_refund": "refund",
    "out_refund": "refund",
    "out_invoice": "customer_invoice",
    "out_receipt": "customer_invoice",
}
# People's papers, private talk and Odoo's own files: never, and no switch.
NEVER = re.compile(
    r"(^|[._])hr([._]|$)|payroll|payslip|salary|recruit|applicant"
    r"|^(base|base_import|bus|digest|discuss|iap|im_livechat|ir|mail|sign|theme"
    r"|web|website)([._]|$)"
    r"|^res\.(company|config|groups|lang|users)([._]|$)"
)
NEVER_FROM = re.compile(r"(^|_)hr(_|$)|payroll|recruitment")
# Files Ocost brought that fit no record hang on their own line in the list.
OWN = "ocost.file"


class OcostScope(models.Model):
    """A model whose records' files go to Ocost, or don't."""

    _name = "ocost.scope"
    _description = "Records whose files Ocost finds"
    _order = "enabled desc, files desc, model"

    model = fields.Char(string="Technical Name", required=True, readonly=True)
    name = fields.Char(compute="_compute_name", string="Records")
    enabled = fields.Boolean(string="Goes to Ocost")
    files = fields.Integer(readonly=True)

    _model_uniq = models.Constraint("unique (model)", "Each model is listed once.")

    @api.depends("model")
    @api.depends_context("lang")
    def _compute_name(self):
        for scope in self:
            model = self.env["ir.model"]._get(scope.model)
            scope.name = model.name or scope.model

    @api.constrains("model", "enabled")
    def _check_never(self):
        for scope in self:
            if scope.enabled and self._never(scope.model):
                raise ValidationError(
                    self.env._("Files of %s never go to Ocost.", scope.name)
                )

    @api.model_create_multi
    def create(self, vals_list):
        scopes = super().create(vals_list)
        self.env.transaction.invalidate_ormcache()
        return scopes

    def write(self, vals):
        res = super().write(vals)
        if "enabled" in vals:
            self.env.transaction.invalidate_ormcache()
            self.env["ocost.file"]._scope_changed(self.mapped("model"))
        return res

    @api.model
    def _never(self, name) -> bool:
        model = self.env.get(name)
        return (
            model is None
            or model._transient
            or model._abstract
            or bool(NEVER.search(name))
            or bool(NEVER_FROM.search(model._original_module or ""))
        )

    @api.model
    @api.ormcache()
    def _enabled(self) -> frozenset:
        """The models whose files go over, checked again against `_never`."""
        # sudo: which models are on is no secret, and every upload asks.
        names = self.sudo().search([("enabled", "=", True)]).mapped("model")
        return frozenset([OWN, *(n for n in names if not self._never(n))])

    @api.model
    def _refresh(self) -> None:
        """Lists the models this database keeps files on, new ones switched
        off unless Odoo's own business apps have them."""
        self.env["ir.attachment"].flush_model()
        self.env.cr.execute(
            """SELECT res_model, count(*) FROM ir_attachment
                WHERE type = 'binary' AND res_field IS NULL AND res_id > 0
                  AND res_model IS NOT NULL
                GROUP BY res_model"""
        )
        counts = dict(self.env.cr.fetchall())
        # sudo: run by the nightly job and by the administrator who connects.
        scopes = {s.model: s for s in self.sudo().search([])}
        new = []
        for name in sorted({*counts, *KINDS} - {OWN}):
            if name in scopes:
                scopes[name].files = counts.get(name, 0)
            elif not self._never(name):
                new.append(
                    {
                        "model": name,
                        "enabled": name in KINDS,
                        "files": counts.get(name, 0),
                    }
                )
        self.sudo().create(new)

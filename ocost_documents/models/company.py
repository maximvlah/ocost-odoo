from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    ocost_folder_id = fields.Many2one("documents.document", ondelete="set null")

    def _ocost_folder(self):
        """The folder "From Ocost", made when the first file needs it. Until
        somebody shares it, only the Documents app's administrators see it."""
        self.ensure_one()
        if not self.ocost_folder_id.active:
            self.ocost_folder_id = self.env["documents.document"].create(
                {
                    "name": self.env._("From Ocost"),
                    "type": "folder",
                    "company_id": self.id,
                    "access_internal": "none",
                    "access_via_link": "none",
                    "owner_id": False,
                }
            )
        return self.ocost_folder_id

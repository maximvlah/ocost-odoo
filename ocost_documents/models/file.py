from odoo import models


class OcostFile(models.Model):
    _inherit = "ocost.file"

    def _place_aside(self, document, content):
        """Into the folder "From Ocost", where people file documents."""
        return (
            self.env["documents.document"]
            .create(
                {
                    "name": self.name or self.env._("Document"),
                    "raw": content,
                    "folder_id": self.company_id._ocost_folder().id,
                    "company_id": self.company_id.id,
                }
            )
            .attachment_id
        )

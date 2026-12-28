from odoo import fields, models

from odoo.addons.ocost.models.folder import CLOSED


class OcostFolder(models.Model):
    """The folder in Documents: its sharing there is what counts, and the
    groups and people of the addon's own list are not used."""

    _inherit = "ocost.folder"

    document_id = fields.Many2one(
        "documents.document", readonly=True, ondelete="set null"
    )

    def _document(self):
        """The folder in Documents, made when something goes into it. Documents
        gives it its parent's sharing; a closed one starts with nobody's."""
        self.ensure_one()
        if not self.document_id.active:
            parent = self.parent_id._document() if self.parent_id else None
            folder = self.env["documents.document"].create(
                {
                    "name": self.name,
                    "type": "folder",
                    "folder_id": parent.id if parent else False,
                    "company_id": self.company_id.id,
                    "owner_id": self.env.ref("base.user_root").id,
                }
            )
            if not parent or self.kind in CLOSED:
                folder._ocost_set_access(("none", "none", {}))
            self.document_id = folder
        return self.document_id

    def write(self, vals):
        res = super().write(vals)
        if "name" in vals:
            for folder in self.sudo():  # administrators rename it
                if folder.document_id and folder.document_id.name != folder.name:
                    folder.document_id.name = folder.name
        return res

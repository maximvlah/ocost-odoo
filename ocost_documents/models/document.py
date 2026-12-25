from odoo import models


class DocumentsDocument(models.Model):
    _inherit = "documents.document"

    def _ocost_shared(self):
        """Never what is in the trash, in one person's own drive, or in the
        folders of the HR apps."""
        if not super()._ocost_shared() or not self.active:
            return False
        folders, folder = self.browse(), self.folder_id
        while folder and folder not in folders:
            folders |= folder
            folder = folder.folder_id
        top = folders[-1:] or self
        if top.owner_id and top.owner_id != self.env.ref("base.user_root"):
            return False
        return not folders & self._ocost_people_folders()

    def _ocost_people_folders(self):
        company = self.env["res.company"]
        names = [
            name
            for name, field in company._fields.items()
            if field.type == "many2one"
            and field.comodel_name == self._name
            and "hr" in (field._module or "").split("_")
        ]
        folders = self.browse()
        for one in company.search([]):
            for name in names:
                folders |= one[name]
        return folders

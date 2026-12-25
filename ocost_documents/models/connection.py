from odoo import models


class OcostConnection(models.Model):
    _inherit = "ocost.connection"

    def action_folder(self):
        """The Documents app, at the folder "Ocost" of one's company."""
        action = self.env["ir.actions.actions"]._for_xml_id("documents.document_action")
        # sudo: only where the folder is; Documents says who sees it.
        connection = self._for_company(self.env.company).sudo()
        root = connection and self.env["ocost.folder"].sudo()._root(connection)
        folder = root and root.document_id
        if folder:
            action["context"] = {"searchpanel_default_user_folder_id": str(folder.id)}
        return action

    def action_share(self):
        """Documents' own sharing, on the folder "Ocost"."""
        self.ensure_one()
        self.check_access("write")
        self.env["ocost.folder"].sudo()._root(self)._document()  # made on first use
        return self.with_company(self.company_id).action_folder()

    def _is_shared(self):
        folders = self.env["ocost.folder"].sudo()  # asked by administrators only
        folders = folders.search([("connection_id", "=", self.id)]).document_id
        return any(
            f.access_internal != "none" or f.access_ids.filtered("role")
            for f in folders
        )

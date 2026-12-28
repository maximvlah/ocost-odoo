from odoo import models

from odoo.addons.ocost.client import Json


class OcostFile(models.Model):
    _inherit = "ocost.file"

    def _document(self):
        """The document of this file, in the trash too."""
        documents = self.env["documents.document"].with_context(active_test=False)
        if not self.attachment:
            return documents
        return documents.search([("attachment_id", "=", self.attachment)], limit=1)

    def _place_in_folder(self, content: bytes):
        self.aside = True
        document = self.env["documents.document"].create(
            {
                "name": self.name or self.env._("Document"),
                "raw": content,
                "folder_id": self.folder_id._document().id,
                "company_id": self.company_id.id,
                "owner_id": self.env.ref("base.user_root").id,
            }
        )
        return document.attachment_id

    def _also_in_folder(self, attachment):
        """The bill's file itself, seen from the project's folder too; where
        Documents keeps the bills' files in a folder already, by a shortcut."""
        res = super()._also_in_folder(attachment)
        documents = self.env["documents.document"].with_context(active_test=False)
        there = documents.search([("attachment_id", "=", attachment.id)], limit=1)
        folder = self.folder_id and self.folder_id._document()
        if folder and there:
            there.action_create_shortcut(str(folder.id))
        elif folder:
            documents.create(
                {
                    "attachment_id": attachment.id,
                    "folder_id": folder.id,
                    "company_id": self.company_id.id,
                    "owner_id": self.env.ref("base.user_root").id,
                }
            )
        return res

    def _lies_in(self, folder) -> bool:
        document = self._document()
        return bool(document) and document.folder_id == folder.document_id

    def _on_record(self) -> bool:
        attachment = self.env["ir.attachment"].browse(self.attachment).exists()
        return attachment.res_model != "documents.document" and super()._on_record()

    def _lies_closed(self) -> bool:
        """In a folder of Ocost's that is closed, or somewhere below one."""
        folder = self._document().folder_id
        ours = self.env["ocost.folder"].search([("document_id", "!=", False)])
        ours = {one.document_id: one for one in ours}
        while folder and folder not in ours:
            folder = folder.folder_id
        return not self._on_record() and bool(folder) and ours[folder]._is_closed()

    def _move(self, folder):
        """Into another folder, and with it to those who see that one."""
        res = super()._move(folder)
        document, there = self._document(), folder._document()
        if not document:
            return res
        document.folder_id = there
        document._ocost_set_access(there._ocost_access())
        return res

    def _drop(self, attachment):
        """Its document goes with it."""
        documents = self.env["documents.document"].with_context(active_test=False)
        documents.search([("attachment_id", "=", attachment.id)]).unlink()
        return super()._drop(attachment.exists())

    def _put_away(self) -> bool:
        """Into Documents' own trash, unless it hangs on a record."""
        document = self._document()
        if self.res_model != document._name or not document.active:
            return False
        document.action_archive()
        return True

    def _back(self) -> None:
        for row in self:
            document = row._document()
            if document and not document.active:
                document.action_unarchive()
        return super()._back()

    def _folders(self, rows) -> list[Json]:
        ours = self.env["ocost.folder"].search(
            [
                ("connection_id", "=", self.connection_id.id),
                ("document_id", "!=", False),
            ]
        )
        ours = {folder.document_id: folder for folder in ours}
        for row in rows:
            document = row._document()
            # A bill's file lies in the bills' folder, its shortcut in Ocost's.
            places = (document.shortcut_ids | document).folder_id
            folder = next((p for p in places if p in ours), places[:1])
            path = []
            while folder and not (folder in ours and ours[folder].kind == "root"):
                step = {"ref": f"{folder._name},{folder.id}", "name": folder.name}
                if folder in ours:
                    step["id"] = ours[folder]._known_as()
                path.insert(0, step)
                folder = folder.folder_id
            if path:
                return path
        return []

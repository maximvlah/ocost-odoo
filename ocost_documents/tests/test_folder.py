from odoo.tests import new_test_user, tagged

from odoo.addons.ocost.tests.common import OcostCase, pdf


@tagged("post_install", "-at_install")
class TestFolder(OcostCase):
    def document(self, text="lift maintenance", **vals):
        folder = self.env["documents.document"].create(
            {
                "name": "Technik",
                "type": "folder",
                "owner_id": False,
                "access_internal": "view",
            }
        )
        return self.env["documents.document"].create(
            {
                "name": f"{text}.pdf",
                "raw": pdf(text),
                "folder_id": folder.id,
                "owner_id": False,
                **vals,
            }
        )

    def test_a_document_goes_over_and_leaves_with_the_trash(self):
        document = self.document()
        self.run_job()
        [file] = self.ocost.files.values()
        [[record]] = file["records"].values()
        self.assertEqual(record["kind"], "document")
        document.action_archive()
        self.run_job()
        self.assertFalse(self.ocost.files)
        document.action_unarchive()
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)

    def test_nobodys_own_drive(self):
        user = new_test_user(self.env, "drive", groups="documents.group_documents_user")
        document = self.document(folder_id=False, owner_id=user.id)
        self.run_job()
        self.assertFalse(self.ocost.files)
        document.write({"owner_id": False, "access_internal": "view"})
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1, "moved to the company's")

    def test_a_folder_moved_into_somebodys_drive(self):
        user = new_test_user(self.env, "drive", groups="documents.group_documents_user")
        document = self.document()
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)
        document.folder_id.write({"owner_id": user.id, "access_internal": "none"})
        self.run_job()
        self.assertFalse(self.ocost.files)

    def test_no_hr_folder(self):
        document = self.document()
        folders = type(document)._ocost_people_folders
        self.patch(
            type(document), "_ocost_people_folders", lambda s: document.folder_id
        )
        self.run_job()
        self.assertFalse(self.ocost.files)
        self.patch(type(document), "_ocost_people_folders", folders)

    def test_what_fits_no_record_goes_into_the_folder(self):
        for name in ("Letter.pdf", "Another.pdf"):
            self.ocost.upload(name, pdf(name))
        self.run_job("fetch")
        self.run_job()
        documents = self.env["documents.document"].search(
            [("folder_id", "=", self.company.ocost_folder_id.id)]
        )
        self.assertEqual(set(documents.mapped("name")), {"Letter.pdf", "Another.pdf"})
        self.assertFalse(self.sent())

    def test_the_search_follows_the_documents_own_rights(self):
        document = self.document(access_internal="none")
        user = new_test_user(
            self.env, "reader", groups="documents.group_documents_user"
        )
        self.run_job()
        search = self.env["ocost.connection"].with_user(user).search_documents
        self.assertFalse(search("lift")["results"])
        document.access_internal = "view"
        self.env.flush_all()
        self.env.invalidate_all()  # as the next request would find it
        self.assertTrue(search("lift")["results"])

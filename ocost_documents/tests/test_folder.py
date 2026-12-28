from odoo.tests import new_test_user, tagged

from odoo.addons.ocost.tests.common import OcostCase, pdf


@tagged("post_install", "-at_install")
class TestFolder(OcostCase):
    def document(self, text="lift maintenance", **vals):
        folder = self.env["documents.document"].create(
            {
                "name": "Technik",
                "type": "folder",
                "owner_id": self.env.ref("base.user_root").id,
                "access_internal": "view",
            }
        )
        return self.env["documents.document"].create(
            {
                "name": f"{text}.pdf",
                "raw": pdf(text),
                "folder_id": folder.id,
                "owner_id": self.env.ref("base.user_root").id,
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
        document.write(
            {"owner_id": self.env.ref("base.user_root").id, "access_internal": "view"}
        )
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1, "moved to the company's")

    def test_a_folder_moved_into_somebodys_drive(self):
        user = new_test_user(self.env, "drive", groups="documents.group_documents_user")
        document = self.document()
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)
        document.folder_id.write({"owner_id": user.id, "access_internal": "none"})
        self.run_job()
        [file] = self.ocost.files.values()
        self.assertFalse(file["said"]["records"], "known, and on no record")

    def test_no_hr_folder(self):
        document = self.document()
        folders = type(document)._ocost_people_folders
        self.patch(
            type(document), "_ocost_people_folders", lambda s: document.folder_id
        )
        self.run_job()
        self.assertFalse(self.ocost.files)
        self.patch(type(document), "_ocost_people_folders", folders)

    def folders(self):
        return self.env["ocost.folder"].search([])

    def test_ocosts_folders_in_documents(self):
        tower = {"id": "1", "name": "Tower B", "kind": "project"}
        self.ocost.upload("Letter.pdf", pdf("letter"))
        self.ocost.upload("Plan.pdf", pdf("plan"), folders=[tower])
        self.run_job("fetch")
        self.run_job()
        plan = self.env["documents.document"].search([("name", "=", "Plan.pdf")])
        self.assertEqual(plan.folder_id.name, "Tower B")
        self.assertEqual(plan.folder_id.folder_id.name, "Ocost")
        self.assertFalse(self.sent())
        plan.folder_id.name = "Turm B"
        self.assertIn("Turm B", self.folders().mapped("name"))

    def test_moved_out_of_ocosts_folders_it_stays_known(self):
        """Into another folder, into somebody's own drive: Ocost is told where,
        and throws nothing away."""
        self.ocost.upload("Letter.pdf", pdf("letter"))
        self.run_job("fetch")
        self.run_job()
        letter = self.env["documents.document"].search([("name", "=", "Letter.pdf")])
        technik = self.document("other").folder_id
        letter.folder_id = technik
        self.run_job()
        [said] = [f["said"] for f in self.ocost.files.values() if "said" in f][:1]
        self.assertEqual([f["name"] for f in said["folders"]], ["Technik"])
        letter.write({"folder_id": False, "owner_id": self.env.user.id})
        self.run_job()
        self.assertFalse(self.ocost.trash)

    def test_into_ones_own_drive_is_not_deleted(self):
        document = self.document()
        self.run_job()
        document.write(
            {"folder_id": False, "owner_id": self.env.ref("base.user_admin").id}
        )
        self.run_job()
        [file] = self.ocost.files.values()
        self.assertFalse(file["said"]["records"])

    def test_a_full_folder_is_one_note(self):
        document = self.document()
        folder = document.folder_id
        for i in range(5):
            self.document(str(i), folder_id=folder.id)
        self.run_job()
        folder.name = "Technik 2"
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.env.cr.execute("SELECT id FROM ocost_outbox")
        self.assertLessEqual(self.env.cr.rowcount, 2)
        self.run_job()
        names = {f["said"]["folders"][0]["name"] for f in self.ocost.files.values()}
        self.assertEqual(names, {"Technik 2"})

    def test_thrown_away_and_back_in_odoo(self):
        file_id = self.ocost.upload("Letter.pdf", pdf("letter"))
        self.run_job("fetch")
        self.run_job()
        letter = self.env["documents.document"].search([("name", "=", "Letter.pdf")])
        letter.action_archive()
        self.run_job()
        self.assertIn(file_id, self.ocost.trash)
        letter.action_unarchive()
        self.run_job()
        self.assertEqual([f["name"] for f in self.ocost.files.values()], ["Letter.pdf"])

    def test_added_by_hand_to_a_closed_folder_stays_here(self):
        """Ocost isn't handed confidential files yet, nor is it from here."""
        slips = {"id": None, "name": "Pay slips", "kind": "people"}
        self.ocost.upload("Slip.pdf", pdf("slip"), folders=[slips])
        self.run_job("fetch")
        closed = self.folders().filtered(lambda f: f.kind == "people").document_id
        self.document("mine", folder_id=closed.id)
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)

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

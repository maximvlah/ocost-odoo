from odoo.tests import tagged

from .common import TOKEN, OcostCase, pdf
from .fake_ocost import Refusal


@tagged("post_install", "-at_install")
class TestSync(OcostCase):
    # Odoo → Ocost

    def test_a_file_goes_over_with_its_record(self):
        attachment = self.attach(self.partner)
        self.run_job()
        [file] = self.ocost.files.values()
        [[record]] = file["records"].values()
        self.assertEqual(file["content"], attachment._ocost_bytes())
        self.assertEqual(record["ref"], f"res.partner,{self.partner.id}")
        self.assertEqual(record["kind"], "partner")
        self.assertEqual(file["reading"], "full")
        line = self.line(attachment)
        self.assertEqual(line.state, "reading")
        self.run_job("fetch")
        self.assertEqual(line.state, "done")
        self.assertEqual(line.record_name, "Aufzug West KG")
        self.assertEqual(len(self.env["ocost.file"].search([])), 1, "nothing back")

    def test_the_same_bytes_are_one_file(self):
        other = self.env["res.partner"].create({"name": "Seiltechnik West"})
        self.attach(self.partner)
        second = self.attach(other)
        self.run_job()
        [file] = self.ocost.files.values()
        [records] = file["records"].values()
        self.assertEqual(len(records), 2)
        second.unlink()
        self.run_job()
        [records] = file["records"].values()
        self.assertEqual([r["name"] for r in records], ["Aufzug West KG"])
        self.assertEqual(len(self.ocost.files), 1)

    def test_deleted_in_odoo_it_leaves(self):
        attachment = self.attach(self.partner)
        self.run_job()
        attachment.unlink()
        self.run_job()
        self.assertFalse(self.ocost.files)

    def test_its_record_deleted(self):
        partner = self.partner.copy()
        self.attach(partner)
        self.run_job()
        partner.unlink()
        self.run_job()
        self.assertFalse(self.ocost.files)

    def test_deleted_while_ocost_reads_it(self):
        attachment = self.attach(self.partner)
        self.run_job()
        line = self.line(attachment)
        attachment.unlink()

        def reading(method, _path):
            if method == "PUT":
                raise Refusal(409, "urn:ocost:file:reading")

        self.ocost.fail = reading
        self.run_job()
        self.ocost.fail = None
        self.assertEqual(line.state, "todo", "asked again, not given up")
        line.next_try = "2026-01-01 00:00:00"
        self.run_job()
        self.assertFalse(self.ocost.files)

    def test_other_bytes_are_another_file(self):
        attachment = self.attach(self.partner, "one")
        self.run_job()
        attachment.raw = pdf("two")
        self.run_job()
        [file] = self.ocost.files.values()
        self.assertEqual(file["content"], pdf("two"))

    def test_relinked(self):
        other = self.env["res.partner"].create({"name": "Seiltechnik West"})
        attachment = self.attach(self.partner)
        self.run_job()
        attachment.res_id = other.id
        self.run_job()
        [file] = self.ocost.files.values()
        [[record]] = file["records"].values()
        self.assertEqual(record["name"], "Seiltechnik West")
        self.assertEqual(len(self.sent()), 1, "never sent twice")

    def test_a_mail_draft_goes_over_once_it_is_sent(self):
        attachment = self.env["ir.attachment"].create(
            {"name": "A.pdf", "raw": pdf("x"), "res_model": "mail.compose.message"}
        )
        self.run_job()
        self.assertFalse(self.ocost.files)
        self.partner.message_post(body="Here", attachment_ids=attachment.ids)
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)

    def test_sent_again_while_ocost_deletes_it(self):
        """Kept, says Ocost, until its deletion was heard: asked once more."""
        attachment = self.attach(self.partner)
        with self.ocost_down(409, urn="urn:ocost:file:kept"):
            self.run_job()
        line = self.line(attachment)
        self.assertEqual(line.state, "todo")
        line.next_try = "2026-01-01 00:00:00"
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)

    def test_not_taken_said_once(self):
        attachment = self.attach(self.partner)
        with self.ocost_down(409):
            self.run_job()
        line = self.line(attachment)
        self.assertEqual(line.state, "held")
        self.connection.compared_at = False
        self.run_job()
        self.assertFalse(self.ocost.files, "the comparison doesn't insist")
        line.action_again()
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1, "a person's press does")

    # What was there before

    def test_the_first_import(self):
        attachments = [self.attach(self.partner, f"old {i}") for i in range(5)]
        old, there = attachments[0], attachments[1]
        self.env.cr.execute(
            "UPDATE ir_attachment SET create_date = '2020-01-01' WHERE id = %s",
            [old.id],
        )
        self.env.cr.precommit.data.pop("ocost", None)
        self.env.cr.precommit.clear()
        self.env.invalidate_all()
        self.ocost.upload("there.pdf", there._ocost_bytes())
        self.connection.write({"import_done": False, "import_next": 0})
        self.connection.import_paused = True
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1, "paused")
        self.connection.action_pause()
        self.run_job()
        self.assertTrue(self.connection.import_done)
        by_content = {f["content"]: f for f in self.ocost.files.values()}
        self.assertEqual(by_content[old._ocost_bytes()]["reading"], "search")
        self.assertEqual(by_content[attachments[4]._ocost_bytes()]["reading"], "full")
        sent = {a._ocost_bytes() for a in attachments} <= by_content.keys()
        self.assertTrue(sent)
        self.assertEqual(
            len(self.sent()), len(by_content) - 1, "what Ocost has isn't sent"
        )
        self.assertTrue(
            by_content[there._ocost_bytes()]["records"], "but knows its record"
        )

    def test_at_night_only(self):
        self.connection.at_night = True
        self.company.partner_id.tz = "UTC"
        now = self.env.cr.now()
        with self.subTest(now):
            night = now.hour >= 20 or now.hour < 6
            self.assertEqual(self.connection._import_now(), night)

    def test_the_comparison_mends_both_sides(self):
        lost, kept, gone, deleted = (self.attach(self.partner, x) for x in "abcd")
        self.run_job()
        self.run_job("fetch")
        files = {f["content"]: f["id"] for f in self.ocost.files.values()}
        del self.ocost.files[files[lost._ocost_bytes()]]  # without a word
        self.ocost.delete(files[deleted._ocost_bytes()])  # by a person
        self.env.cr.execute("DELETE FROM ir_attachment WHERE id = %s", [gone.id])
        unseen = self.attach(self.partner, "unseen")
        self.env.cr.precommit.data.pop("ocost", None)
        self.env.cr.precommit.clear()
        self.env.invalidate_all()
        missed = self.ocost.upload("missed.pdf", pdf("missed"))
        self.ocost.events.pop()
        self.connection.list_until = "2026-01-01 00:00:00"
        self.run_job("compare")
        self.run_job()
        self.run_job("fetch")
        self.run_job()
        self.line(deleted).next_try = "2026-01-01 00:00:00"
        self.run_job("fetch")
        self.run_job()
        there = {f["content"] for f in self.ocost.files.values()}
        on_records = {a._ocost_bytes() for a in (kept, deleted, unseen)}
        self.assertEqual(there, on_records | {pdf("missed")}, "Odoo keeps its own")
        self.assertTrue(deleted.exists())
        self.assertTrue(self.line(lost).forgotten, "never sent again unasked")
        self.line(lost).action_again()
        self.run_job()
        self.assertIn(lost.name, {f["name"] for f in self.ocost.files.values()})
        brought = self.env["ocost.file"].search([("ocost_id", "=", missed)])
        self.assertTrue(brought.attachment)

    # Ocost → Odoo

    def test_a_file_from_ocost_arrives_once(self):
        self.ocost.upload("Letter.pdf", pdf("letter"))
        self.run_job("fetch")
        line = self.env["ocost.file"].search([("direction", "=", "in")])
        attachment = self.env["ir.attachment"].browse(line.attachment)
        self.assertEqual(attachment._ocost_bytes(), pdf("letter"))
        self.run_job()
        self.assertEqual(line.state, "filed")
        self.assertFalse(self.sent(), "never sent back")
        self.connection.cursor = False  # the same feed once more
        self.run_job("fetch")
        self.connection.compared_at = False
        self.run_job("compare")
        self.run_job()
        found = self.env["ir.attachment"].search_count(
            [("checksum", "=", attachment.checksum), ("id", "!=", 0)]
        )
        self.assertEqual(found, 1)
        self.assertFalse(self.sent())

    def test_a_file_odoo_has_already(self):
        attachment = self.attach(self.partner, "both")
        file_id = self.ocost.upload("Both.pdf", pdf("both"))
        self.run_job("fetch")
        self.run_job()
        [line] = self.env["ocost.file"].search([])
        self.assertEqual((line.attachment, line.ocost_id), (attachment.id, file_id))
        self.assertFalse(self.sent())

    def test_gone_from_ocost_for_good_it_stays(self):
        attachment = self.attach(self.partner)
        self.run_job()
        [file_id] = self.ocost.files
        self.ocost.delete(file_id)
        del self.ocost.trash[file_id]
        self.run_job("fetch")
        self.run_job()
        attachment.name = "Another name.pdf"
        self.run_job()
        self.assertTrue(attachment.exists())
        self.assertTrue(self.line(attachment).forgotten)
        self.assertFalse(self.ocost.files, "not sent again by itself")

    def test_what_was_there_before_connecting_comes_too(self):
        """Once, by the list, and into its folder alone: never as a bill."""
        self.connection.connected_at = "2099-01-01 00:00:00"
        self.ocost.upload(
            "Old.pdf",
            pdf("old"),
            kind="invoice",
            direction="incoming",
            belongs_to=[{"record": {"ref": f"res.partner,{self.partner.id}"}}],
        )
        self.ocost.events.clear()
        self.connection.list_until = False
        self.run_job("fetch")
        self.run_job()
        row = self.env["ocost.file"].search([])
        self.assertEqual((row.state, row.folder_id.kind), ("filed", "root"))
        self.assertFalse(self.sent())
        self.connection.list_until = False
        self.run_job("fetch")
        self.assertEqual(self.env["ocost.file"].search_count([]), 1)

    def test_away_longer_than_the_feed_is_kept(self):
        self.ocost.upload("Missed.pdf", pdf("missed"))
        self.ocost.events.clear()
        self.connection.cursor = "old"
        self.run_job("fetch")
        self.run_job("compare")
        self.run_job()
        self.run_job("fetch")
        self.assertTrue(self.env["ocost.file"].search([]).attachment)

    def test_on_the_record_it_names(self):
        self.ocost.upload(
            "L-1.pdf",
            pdf("note"),
            kind="contract",
            belongs_to=[
                {
                    "record": {"ref": f"res.partner,{self.partner.id}"},
                    "why": "number",
                    "number": "1",
                }
            ],
        )
        self.run_job("fetch")
        line = self.env["ocost.file"].search([])
        self.assertEqual(line.res_model, "res.partner")
        self.assertEqual(line.res_id, self.partner.id)

    def test_never_guessed_between_two(self):
        other = self.env["res.partner"].create({"name": "Another"})
        refs = [f"res.partner,{p.id}" for p in (self.partner, other)]
        self.ocost.upload(
            "L-2.pdf",
            pdf("two"),
            kind="contract",
            belongs_to=[{"record": {"ref": r}} for r in refs],
        )
        self.run_job("fetch")
        self.assertNotEqual(self.env["ocost.file"].search([]).res_model, "res.partner")

    # Companies

    def test_each_company_to_its_own_business(self):
        second = self.env["res.company"].create({"name": "Zweite GmbH"})
        third = self.env["res.company"].create({"name": "Dritte GmbH"})
        self.connect(second, "ocost_sk_second", "Zweite GmbH")
        for company in (self.company, second, third):
            partner = self.env["res.partner"].create(
                {"name": company.name, "company_id": company.id}
            )
            self.attach(partner, company.name)
        self.run_job()
        sent = {f["content"]: f["by"] for f in self.ocost.files.values()}
        self.assertEqual(
            sent,
            {
                pdf(self.company.name): self.ocost.tokens[TOKEN]["id"],
                pdf("Zweite GmbH"): self.ocost.tokens["ocost_sk_second"]["id"],
            },
            "a company without a connection sends nothing",
        )

    def test_a_record_that_changes_company(self):
        second = self.env["res.company"].create({"name": "Zweite GmbH"})
        self.connect(second, "ocost_sk_second", "Zweite GmbH")
        self.partner.company_id = self.company
        self.attach(self.partner)
        self.run_job()
        self.partner.company_id = second
        self.run_job()
        [file] = self.ocost.files.values()
        self.assertEqual(file["by"], self.ocost.tokens["ocost_sk_second"]["id"])

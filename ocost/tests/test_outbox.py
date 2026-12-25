import base64
import inspect
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger
from odoo.tools.binary import BinaryBytes

from ..client import Client
from .common import OcostCase


@tagged("post_install", "-at_install")
class TestOutbox(OcostCase):
    def noted(self):
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.env.cr.execute("SELECT attachment FROM ocost_outbox WHERE attachment > 0")
        return {r[0] for r in self.env.cr.fetchall()}

    def test_no_call_in_a_persons_transaction(self):
        with patch.object(Client, "call") as call:
            attachment = self.attach(self.partner)
            attachment.name = "B.pdf"
            self.partner.name = "Aufzug Ost KG"
            attachment.unlink()
            self.assertIn(attachment.id, self.noted())
        call.assert_not_called()

    def test_one_note_and_one_wake_for_many(self):
        self.env["ir.cron.trigger"].search([]).unlink()
        files = [self.attach(self.partner, str(i)) for i in range(20)]
        self.assertEqual(self.noted(), {f.id for f in files})
        wakes = self.env["ir.cron.trigger"].search_count(
            [("cron_id", "=", self.cron("send").id)]
        )
        self.assertEqual(wakes, 1)

    def test_an_upload_costs_one_insert(self):
        """What an upload pays for: a note and the wake, nothing per file."""
        self.attach(self.partner, "warm")
        self.noted()
        vals = {"res_model": "res.partner", "res_id": self.partner.id}
        many = [{**vals, "name": f"{i}.pdf", "raw": b"%PDF"} for i in range(50)]
        self.env["ir.attachment"].create(many)
        self.env.flush_all()
        with self.assertQueryCountLess(6):
            self.env.cr.precommit.run()

    def assertQueryCountLess(self, most):
        return self.assertQueryCount(most, flush=False)

    def test_nothing_is_noted_without_a_connection(self):
        self.connection.state = "new"
        self.attach(self.partner)
        self.assertFalse(self.noted())

    def test_whoever_uploads(self):
        user = new_test_user(
            self.env, "clerk", groups="base.group_user,base.group_partner_manager"
        )
        attachment = self.attach(self.partner.with_user(user)).with_user(user)
        attachment.unlink()
        self.assertTrue(self.noted())

    def test_a_record_renamed_or_archived_notes_its_files(self):
        attachment = self.attach(self.partner)
        self.run_job()
        self.partner.name = "Aufzug Süd KG"
        self.assertIn(attachment.id, self.noted())
        self.run_job()
        [file] = self.ocost.files.values()
        [[record]] = file["records"].values()
        self.assertEqual(record["name"], "Aufzug Süd KG")
        self.partner.active = False
        self.assertIn(attachment.id, self.noted())
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1, "archived is not deleted")

    def test_other_changes_note_nothing(self):
        self.attach(self.partner)
        self.run_job()
        self.partner.comment = "Calls back on Monday"
        self.assertFalse(self.noted())

    def test_an_image_field_is_no_file(self):
        self.partner.image_1920 = BinaryBytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGA"
                "WjR9awAAAABJRU5ErkJggg=="
            )
        )
        self.assertFalse(self.noted())

    def test_one_line_per_file_latest_state_wins(self):
        attachment = self.attach(self.partner)
        self.noted()
        attachment.name = "B.pdf"
        self.noted()
        attachment.name = "C.pdf"
        self.run_job()
        self.assertEqual(self.line(attachment).name, "C.pdf")
        self.assertEqual([f["name"] for f in self.ocost.files.values()], ["C.pdf"])
        self.assertEqual(len(self.sent()), 1)

    def test_offline_waits_and_goes_over_later(self):
        attachment = self.attach(self.partner)
        with self.ocost_down():
            self.run_job()
        line = self.line(attachment)
        self.assertEqual(line.state, "todo")
        self.assertFalse(line.tries, "the network's fault, not the file's")
        self.assertTrue(self.connection.retry_at)
        self.assertIn("reached", self.connection.problem)
        self.connection.retry_at = "2026-01-01 00:00:00"
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)
        self.assertFalse(self.connection.problem)

    def test_asked_to_go_slower(self):
        """Exactly as long as Ocost says, then the same call again."""
        for i, seconds in enumerate((60, 1)):
            attachment = self.attach(self.partner, f"wait {seconds}")
            before = fields.Datetime.now()
            with self.ocost_down(429, "urn:ocost:key:rate", **{"Retry-After": seconds}):
                self.run_job()
            wait = (self.connection.retry_at - before).total_seconds()
            self.assertGreaterEqual(wait, seconds)
            self.assertLessEqual(wait, seconds + 3)
            self.assertFalse(self.line(attachment).tries, "not this file's fault")
            self.assertEqual(len(self.ocost.files), i)
            self.connection.retry_at = before
            self.run_job()
            self.assertEqual(len(self.ocost.files), i + 1, "dropped nothing")

    def test_one_bad_file_holds_up_no_other(self):
        bad, good = self.attach(self.partner, "bad"), self.attach(self.partner, "good")
        send = Client.send_file

        def picky(client, name, content, *args):
            if b"bad" in content:
                raise ValueError("Boom")
            return send(client, name, content, *args)

        with (
            patch.object(Client, "send_file", picky),
            mute_logger("odoo.addons.ocost.models.file"),
        ):
            self.run_job()
        self.assertEqual(self.line(bad).state, "todo")
        self.assertEqual(self.line(bad).tries, 1)
        self.assertGreater(
            self.line(bad).next_try, self.env.cr.now().replace(tzinfo=None)
        )
        self.assertTrue(self.line(good).ocost_id)

    def test_a_claimed_file_is_left_alone_until_its_worker_is_gone(self):
        attachment = self.attach(self.partner)
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.startPatcher(patch.object(self.env.cr, "commit"))  # it goes on here
        File = self.env["ocost.file"]
        File._empty_outbox()
        first = File._claim()
        self.assertEqual(first.attachment, attachment.id)
        self.assertFalse(File._claim(), "held by the first worker")
        first.next_try = "2026-01-01 00:00:00"  # as six minutes after a crash
        self.assertEqual(File._claim(), first)

    def test_the_job_locks_past_what_another_holds(self):
        self.assertIn(
            "SKIP LOCKED", inspect.getsource(type(self.env["ocost.file"])._claim)
        )

import logging
import pathlib
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock as Mock
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.modules.neutralize import neutralize_database
from odoo.tests import new_test_user, tagged
from odoo.tools import config

from ..client import Client, OcostError, is_ours
from ..seal import seal, server_mark, unseal
from .common import TOKEN, OcostCase


@tagged("post_install", "-at_install")
class TestConnect(OcostCase):
    def setUp(self):
        super().setUp()
        self.connection.action_disconnect()

    def ask(self):
        self.connection.action_connect()
        self.connection.poll_next = False

    def test_a_code_then_a_yes_then_start(self):
        self.ocost.allow = False
        self.ask()
        self.assertEqual(self.connection.state, "asking")
        self.assertEqual(self.connection.user_code, "WDJB-MJHT")
        [asked] = self.ocost.devices.values()
        self.assertEqual(asked["instance"]["company"], self.company.name)
        self.assertEqual(self.connection.poll(), "asking")
        asked["allowed"] = True
        self.connection.poll_next = False
        self.assertEqual(self.connection.poll(), "choosing")
        self.assertEqual(self.connection.business_name, "Muster Handel GmbH")
        self.assertFalse(self.connection.user_code)
        self.attach(self.partner)
        self.run_job()
        self.assertFalse(self.ocost.files, "nothing goes over before Start")
        self.connection.action_start()
        self.run_job()
        self.assertGreaterEqual(len(self.ocost.files), 1)

    def test_the_plan_is_said_before_anything_is_sent(self):
        """What each choice reads in full, the longest that fits prepared."""
        for i, days in enumerate((1, 30, 60, 120, 300)):
            attachment = self.attach(self.partner, f"plan {i}")
            self.env.cr.execute(
                "UPDATE ir_attachment SET create_date = %s WHERE id = %s",
                [fields.Datetime.now() - timedelta(days=days), attachment.id],
            )
        self.ocost.plan = {"included": 200, "left": 0, "renews_on": "2027-01-01"}
        self.ask()
        self.connection.poll()
        self.assertEqual(self.connection.full_months, "0", "never more than is left")
        counts = self.connection._plan_counts()
        # Odoo's own demo files are there too: only ours are counted here.
        self.assertEqual(counts["0"], 0)
        self.assertGreaterEqual(counts["3"], 3)
        self.assertEqual(counts["6"], counts["3"] + 1)
        self.assertEqual(counts["12"], counts["6"] + 1)
        self.ocost.plan["left"] = counts["6"]
        self.connection._plan()
        self.assertEqual(self.connection.full_months, "6")
        said = f"About {counts['6']} documents count in your plan. "
        said += f"{counts['6']} of 200 are left this month."
        self.assertEqual(self.connection.plan_words, said)
        self.assertIn(f"12 months: about {counts['12']}", self.connection.plan_choices)
        self.connection.full_months = "12"
        self.assertIn("from 01/01/2027", self.connection.plan_words)
        self.assertFalse(self.ocost.files)

    def test_an_ocost_that_says_nothing_of_the_plan(self):
        self.ask()
        self.connection.poll()
        self.assertEqual(self.connection.full_months, "3")
        self.assertFalse(self.connection.plan_words or self.connection.plan_choices)

    def test_polled_no_more_often_than_asked(self):
        self.ocost.allow = False
        self.ask()
        self.connection.poll()
        self.connection.poll()
        self.assertEqual(len(self.sent(path="/oauth/token")), 1)

    def test_connecting_opens_soon(self):
        """News, no failure: nothing is asked again before somebody tries."""
        self.ocost.open = False
        with self.assertNoLogs("odoo.addons.ocost", "WARNING"):
            self.connection.action_connect()
            self.assertTrue(self.connection.opens_soon)
            self.assertEqual(self.connection.state, "new")
            self.env["res.lang"]._activate_lang("de_DE")
            for lang, page in (("en_US", "en"), ("de_DE", "de")):
                docs = self.connection.with_context(lang=lang).action_docs()
                self.assertEqual(docs["url"], f"https://ocost.io/docs/{page}/odoo")
            self.assertFalse(self.connection.problem)
            asked = len(self.ocost.calls)
            self.run_job("fetch")
            self.run_job()
            self.assertEqual(len(self.ocost.calls), asked)
            # Closed again while a code waits for its yes.
            self.ocost.open, self.ocost.allow = True, False
            self.ask()
            self.assertFalse(self.connection.opens_soon)
            self.ocost.open = False
            self.assertEqual(self.connection.poll(), "new")
            self.assertTrue(self.connection.opens_soon)
            self.assertFalse(self.connection.problem)
        self.ocost.open = self.ocost.allow = True
        self.ask()
        self.assertEqual(self.connection.poll(), "choosing")

    def test_refused(self):
        self.ocost.allow = None
        self.ask()
        self.assertEqual(self.connection.poll(), "new")
        self.assertEqual(self.connection.problem, "Refused in Ocost.")

    def test_the_minute_job_asks_when_the_page_is_closed(self):
        self.ask()
        self.run_job("fetch")
        self.assertEqual(self.connection.state, "choosing")

    def test_only_an_administrator(self):
        user = new_test_user(self.env, "clerk", groups="base.group_user")
        connection = self.connection.with_user(user)
        with self.assertRaises(AccessError):
            connection.action_settings()
        for call in ("action_connect", "action_start", "action_disconnect", "poll"):
            with self.assertRaises(AccessError):
                getattr(connection, call)()
        with self.assertRaises(AccessError):
            connection.read(["state"])

    def test_nobody_reads_the_token(self):
        self.connection.token = seal(self.env, TOKEN)
        connection = self.connection.with_user(self.env.ref("base.user_admin"))
        with self.assertRaises(AccessError):
            connection.read(["token"])
        with self.assertRaises(AccessError):
            connection.export_data(["token"])
        self.assertNotIn("token", connection.fields_get())
        self.assertNotIn("device_code", connection.fields_get())

    def test_the_token_is_in_no_log(self):
        self.ask()
        with self.assertLogs(level=logging.DEBUG) as logs:
            self.connection.poll()
            self.connection.action_start()
            self.attach(self.partner)
            self.run_job()
            with self.ocost_down():
                self.connection._fetch()
            logging.getLogger("test").debug("at least one line")
        token = unseal(self.env, self.connection.sudo().token)
        self.assertNotIn(token, "\n".join(logs.output))
        with self.ocost_down(), self.assertRaises(OcostError) as e:
            Client(TOKEN).search({"q": "a secret question"})
        self.assertNotIn(TOKEN, repr(e.exception))
        self.assertNotIn("secret question", repr(e.exception))

    def test_the_address_is_ocosts(self):
        self.assertFalse(is_ours("https://example.com/connect"))
        self.assertFalse(is_ours("https://ocost.io.example.com/connect"))
        self.addCleanup(setattr, self.ocost, "base", self.ocost.base)
        self.ocost.base = "https://example.com"
        with self.assertRaises(UserError):
            self.connection.action_connect()

    def copied(self):
        """The same database under another name or id."""
        self.connection.sudo().write({"state": "on", "token": seal(self.env, TOKEN)})
        self.connection.instance = self.connection._this_instance()
        self.env["ir.config_parameter"].set_str("database.uuid", "another")

    def test_a_copy_does_not_go_on(self):
        self.copied()
        self.ocost.calls.clear()
        self.attach(self.partner)
        self.run_job()
        self.assertFalse(self.ocost.calls)
        self.assertEqual(self.connection.state, "copy")
        self.assertIn("copy", self.connection.problem)

    def test_moved_not_copied(self):
        self.copied()
        self.run_job("fetch")
        self.assertEqual(self.connection.state, "copy")
        self.connection.action_original()
        self.run_job("fetch")
        self.assertEqual(self.connection.state, "on")

    def test_restored_on_another_server(self):
        """The same name and `database.uuid`, as a plain restore keeps them."""
        self.connection.sudo().write({"state": "on", "token": seal(self.env, TOKEN)})
        self.connection.instance = self.connection._this_instance()
        self.connection._client()
        with (
            tempfile.TemporaryDirectory() as elsewhere,
            patch.dict(config.options, {"data_dir": elsewhere}),
            self.assertRaises(OcostError) as e,
        ):
            self.connection._client()
        self.assertEqual(e.exception.kind, "copy")

    def test_the_secret_is_there_whole_for_every_worker(self):
        with (
            tempfile.TemporaryDirectory() as fresh,
            patch.dict(config.options, {"data_dir": fresh}),
            ThreadPoolExecutor(16) as workers,
        ):
            env = Mock()
            env.__getitem__.return_value._storage.return_value = "file"
            marks = set(workers.map(lambda _i: server_mark(env), range(64)))
            self.assertEqual(len(marks), 1)
            self.assertEqual(len(list(pathlib.Path(fresh).iterdir())), 1)

    def test_the_key_is_sealed_with_what_is_not_in_the_database(self):
        self.connection.token = seal(self.env, TOKEN)
        self.env.flush_all()
        self.env.cr.execute("SELECT token FROM ocost_connection")
        self.assertNotIn(TOKEN, str(self.env.cr.fetchall()))
        with (
            tempfile.TemporaryDirectory() as elsewhere,
            patch.dict(config.options, {"data_dir": elsewhere}),
            self.assertRaises(OcostError),
        ):
            unseal(self.env, self.connection.token)

    def test_a_copy_does_not_search(self):
        self.copied()
        self.ocost.calls.clear()
        found = self.env["ocost.connection"].search_documents("lift")
        self.assertTrue(found["offline"])
        self.assertFalse(self.ocost.calls)

    def test_neutralized(self):
        self.connection.sudo().write({"state": "on", "token": seal(self.env, TOKEN)})
        self.env.flush_all()
        cr: Any = self.env.cr  # a test's cursor, which Odoo types apart
        neutralize_database(cr)  # as Odoo does it for a copy
        self.env.invalidate_all()
        self.env.transaction.invalidate_ormcache()
        self.assertEqual(self.connection.state, "copy")
        self.assertFalse(self.connection.sudo().token)
        self.env["ir.config_parameter"].set_bool("database.is_neutralized", True)
        with self.assertRaises(UserError):
            self.connection.action_connect()

    def test_ended_in_ocost(self):
        self.connection.sudo().write(
            {"state": "on", "token": seal(self.env, "ocost_sk_gone")}
        )
        self.connection.instance = self.connection._this_instance()
        self.run_job("fetch")
        self.assertEqual(self.connection.state, "revoked")

    def test_the_same_connection_goes_on_where_it_was(self):
        self.connection.sudo().write({"ocost_id": "the same", "cursor": "7"})
        connect = self.ocost.connect
        self.addCleanup(setattr, self.ocost, "connect", connect)
        self.ocost.connect = lambda token, *a: connect(token, *a) | {"id": "the same"}
        self.ask()
        self.connection.poll()
        self.assertEqual(self.connection.cursor, "7")

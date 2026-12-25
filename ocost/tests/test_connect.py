import logging
import pathlib
import tempfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock as Mock
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import config, file_path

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

    def test_polled_no_more_often_than_asked(self):
        self.ocost.allow = False
        self.ask()
        self.connection.poll()
        self.connection.poll()
        self.assertEqual(len(self.sent(path="/oauth/token")), 1)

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
        sql = pathlib.Path(file_path("ocost/data/neutralize.sql")).read_text("utf-8")
        self.env.cr.execute(sql)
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

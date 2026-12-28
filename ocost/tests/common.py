import os
from contextlib import contextmanager
from unittest.mock import patch

from odoo.tests import TransactionCase

from ..seal import seal
from . import fake_ocost
from .fake_ocost import Refusal

# One page with a line of text, enough for a PDF viewer.
PDF = b"""%%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 400]/Contents 4 0 R/Resources
<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>endobj
4 0 obj<</Length %d>>stream
%s
endstream endobj
trailer<</Root 1 0 R/Size 5>>
"""
TOKEN = "ocost_sk_abcdefghijkl_secret"


def pdf(text):
    line = b"BT /F1 12 Tf 20 300 Td (%s) Tj ET" % text.encode()
    return PDF % (len(line), line)


class WithOcost:
    """A test beside a small Ocost on 127.0.0.1, connected to it."""

    @classmethod
    def start_ocost(cls):
        cls.ocost, httpd = fake_ocost.serve()
        cls.addClassCleanup(httpd.server_close)
        cls.addClassCleanup(httpd.shutdown)
        # Odoo's own `startClassPatcher` knows no `patch.dict`.
        server = patch.dict(os.environ, {"OCOST_SERVER": cls.ocost.base})
        server.__enter__()
        cls.addClassCleanup(server.__exit__, None, None, None)
        cls.company = cls.env.company
        cls.connection = cls.connect(cls.company, TOKEN)

    @classmethod
    def connect(cls, company, token, business="Muster Handel GmbH"):
        connection = cls.env["ocost.connection"].create({"company_id": company.id})
        held = cls.ocost.connect(token, business)
        connection.sudo().write(
            {
                "state": "on",
                "token": seal(cls.env, token),
                "ocost_id": held["id"],
                "business_name": business,
                "instance": connection._this_instance(),
                "connected_at": "2026-01-01 00:00:00",
                "import_done": True,
                "compared_at": "2026-01-01 00:00:00",
                "list_until": "2099-01-01 00:00:00",
            }
        )
        cls.env["ocost.scope"]._refresh()
        return connection

    def setUp(self):
        super().setUp()
        connections = dict(self.ocost.tokens)
        self.ocost.reset()
        self.ocost.tokens = connections

    def run_job(self, name="send"):
        """Runs a scheduled job as Odoo does, after the commit it waits for."""
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.trigger(self.cron(name))

    def trigger(self, cron):
        """It commits, which only a cursor of its own may do in a test."""
        self.env.flush_all()
        with self.env.registry.cursor() as cr:
            cron.with_env(cron.env(cr=cr)).method_direct_trigger()
        self.env.invalidate_all()

    def cron(self, name):
        return self.env.ref(f"ocost.cron_{name}")

    def attach(self, record, text="Hello from the second page", name="A.pdf", **vals):
        return self.env["ir.attachment"].create(
            {
                "name": name,
                "raw": pdf(text),
                "res_model": record._name,
                "res_id": record.id,
                **vals,
            }
        )

    def hide(self, record):
        """A record rule that hides this one record."""
        self.env["ir.rule"].create(
            {
                "name": "Hidden",
                "model_id": self.env["ir.model"]._get_id(record._name),
                "domain_force": f"[('id', '!=', {record.id})]",
            }
        )

    def line(self, attachment):
        return self.env["ocost.file"].search([("attachment", "=", attachment.id)])

    def sent(self, method="POST", path="/public/v1/files"):
        return [c for c in self.ocost.calls if c[0] == method and c[1].startswith(path)]

    @contextmanager
    def ocost_down(self, status=None, urn="about:blank", **headers):
        """Ocost answers with this status, or not at all."""

        if status:

            def fail(_method: str, _path: str) -> None:
                raise Refusal(status, urn, headers=headers)

            self.ocost.fail = fail
            try:
                yield
            finally:
                self.ocost.fail = None
        else:
            with patch.dict(os.environ, {"OCOST_SERVER": "http://127.0.0.1:9"}):
                yield


class OcostCase(WithOcost, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_ocost()
        cls.partner = cls.env["res.partner"].create(
            {"name": "Aufzug West KG", "is_company": True}
        )

        # The demo data's own files are none of these tests'.
        cls.env.cr.execute(
            "UPDATE ir_attachment SET mimetype = 'text/plain' WHERE res_id > 0"
        )
        cls.env.invalidate_all()

    def setUp(self):
        super().setUp()
        self.registry.enter_test_mode(self.env.cr)
        self.addCleanup(self.registry.leave_test_mode)

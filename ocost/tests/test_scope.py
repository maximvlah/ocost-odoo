from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from .common import OcostCase


@tagged("post_install", "-at_install")
class TestScope(OcostCase):
    def test_never(self):
        never = self.env["ocost.scope"]._never
        for name in (
            "hr.employee",
            "hr.leave",
            "hr.expense",
            "hr.payslip",
            "hr.applicant",
            "sign.request",
            "discuss.channel",
            "mail.message",
            "mail.compose.message",
            "ir.ui.view",
            "ir.attachment",
            "website",
            "website.page",
            "res.users",
            "res.company",
            "no.such.model",
        ):
            self.assertTrue(never(name), name)
        for name in ("res.partner", "account.move", "purchase.order", "stock.picking"):
            if name in self.env:
                self.assertFalse(never(name), name)

    def test_a_model_of_an_hr_module_is_never_one(self):
        model = type(self.env["res.partner.category"])
        with patch.object(model, "_original_module", "my_hr_files"):
            self.assertTrue(self.env["ocost.scope"]._never("res.partner.category"))

    def test_never_cannot_be_switched_on(self):
        with self.assertRaises(ValidationError):
            self.env["ocost.scope"].create({"model": "res.users", "enabled": True})

    def test_a_new_model_is_off_until_switched_on(self):
        category = self.env["res.partner.category"].create({"name": "Lifts"})
        attachment = self.attach(category)
        self.env["ocost.scope"]._refresh()
        scope = self.env["ocost.scope"].search([("model", "=", category._name)])
        self.assertFalse(scope.enabled)
        self.assertEqual(scope.files, 1)
        self.run_job()
        self.assertFalse(self.ocost.files)
        scope.enabled = True
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)
        scope.enabled = False
        self.run_job()
        self.assertEqual(self.line(attachment).state, "gone")
        [file] = self.ocost.files.values()
        self.assertFalse(file["said"]["records"])
        self.assertNotIn("deleted", file["said"], "it is still in Odoo")
        found = self.env["ocost.connection"].search_documents("Hello")["results"]
        self.assertFalse(found, "switched off, they leave the search")

    def test_what_is_never_sent(self):
        """Of a person, of a channel, of a field, a link, too large, too small
        a picture, and a kind Ocost doesn't read."""
        partner = self.partner
        channel = self.env["discuss.channel"].create({"name": "Secret"})
        self.attach(self.env.user)
        self.attach(channel)
        self.attach(partner, res_field="image_1920")
        self.env["ir.attachment"].create(
            [
                {
                    "name": name,
                    "res_model": partner._name,
                    "res_id": partner.id,
                    **vals,
                }
                for name, vals in {
                    "link": {"type": "url", "url": "https://example.com/a.pdf"},
                    "a.zip": {"raw": b"PK\x05\x06" + b"\0" * 18},
                    "a.txt": {"raw": b"Hello"},
                    "logo.png": {"raw": b"\x89PNG\r\n\x1a\n" + b"\0" * 90},
                    "nothing.pdf": {"raw": b""},
                }.items()
            ]
        )
        large = self.attach(partner, "large")
        self.env.cr.execute(
            "UPDATE ir_attachment SET file_size = 26 * 1024 * 1024 WHERE id = %s",
            [large.id],
        )
        large.invalidate_recordset()
        loose = self.attach(partner, "loose")
        loose.res_id = 0
        self.run_job()
        self.assertFalse(self.ocost.files)
        self.connection.import_done = False
        self.run_job()
        self.assertFalse(self.ocost.files)

    def test_a_private_task_stays_private(self):
        if "project.task" not in self.env:
            self.skipTest("Project isn't installed")
        task = self.env["project.task"].create({"name": "Mine"})
        self.attach(task)
        self.run_job()
        self.assertFalse(self.ocost.files)
        task.project_id = self.env["project.project"].create({"name": "Ours"})
        self.run_job()
        self.assertEqual(len(self.ocost.files), 1)

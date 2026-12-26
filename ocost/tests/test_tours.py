from odoo.tests import HttpCase, tagged

from .common import TOKEN, WithOcost, pdf


@tagged("post_install", "-at_install")
class TestTours(WithOcost, HttpCase):
    """The pages in a real browser, beside the small Ocost."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_ocost()
        cls.company = cls.env.ref("base.user_admin").company_id
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.transaction.invalidate_ormcache()
        cls.partner = cls.env["res.partner"].create(
            {"name": "Aufzug West KG", "is_company": True}
        )

    def files(self):
        for name, text in {
            "Wartungsvertrag.pdf": "The yearly lift maintenance covers both lifts",
            "Technikmappe.pdf": "Fahrstuhl geliefert und eingebaut",
        }.items():
            self.attach(self.partner, text, name)
        self.run_job()
        self.assertEqual(len(self.ocost.files), 2)

    def test_search(self):
        self.files()
        self.start_tour("/odoo/ocost", "ocost_search", login="admin")

    def test_a_sentence(self):
        self.files()
        self.ocost.sentences["contracts over 500 in dollars"] = [
            {"field": "kind", "values": ["contract"]},
            {"field": "gross", "gross_min": 500, "above": True},
            {"field": "currency", "values": ["USD"]},
        ]
        for file in self.ocost.files.values():
            file["status"] = "read"
            self.ocost.documents[file["sha256"]] = {
                "kind": "contract",
                "currency": "USD" if "Wartung" in file["name"] else "EUR",
                "totals": {"gross": 900},
            }
        self.start_tour("/odoo/ocost", "ocost_sentence", login="admin")

    def test_search_on_a_phone(self):
        self.browser_size = "375x667"
        self.touch_enabled = True
        self.files()
        self.start_tour("/odoo/ocost", "ocost_search_phone", login="admin")

    def test_command_palette(self):
        self.files()
        self.start_tour("/odoo/ocost", "ocost_palette", login="admin")

    def test_on_a_partner(self):
        self.files()
        url = f"/odoo/res.partner/{self.partner.id}"
        self.start_tour(url, "ocost_partner", login="admin")

    def test_offline(self):
        self.files()
        with self.ocost_down(500):
            self.start_tour("/odoo/ocost", "ocost_offline", login="admin")

    def test_samples_before_connecting(self):
        self.connection.action_disconnect()
        self.start_tour("/odoo/ocost", "ocost_samples", login="admin")

    def test_connect(self):
        self.connection.action_disconnect()
        self.start_tour("/odoo/ocost", "ocost_connect", login="admin")
        self.assertEqual(self.connection.state, "on")
        self.assertNotEqual(self.connection.sudo().token, TOKEN)

    def test_in_sync(self):
        self.files()
        self.ocost.upload("Brief.pdf", pdf("letter"))
        self.run_job("fetch")
        self.start_tour("/odoo/ocost-sync", "ocost_sync", login="admin")

    def test_in_sync_asks(self):
        """What an administrator decides: many deleted at once, and a
        confidential file that lies open."""
        self.files()
        rows = self.env["ocost.file"].search([])
        rows[0].deletion_waits = True
        rows[1].confidential = "told"
        self.start_tour("/odoo/ocost-sync", "ocost_sync_asks", login="admin")
        self.assertFalse(rows[0].deletion_waits)
        self.assertEqual(rows[1].confidential, "seen")

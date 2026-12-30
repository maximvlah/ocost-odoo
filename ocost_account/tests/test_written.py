import base64
import io
import pathlib
import runpy
from typing import Any

from PIL import Image

from odoo.tests import tagged

from odoo.addons.ocost.tests.common import pdf

from .test_bill import SURE
from .test_older import SOLD, OlderCase

UA = {"scheme": "UA_EDRPOU", "value": "32855961", "valid": True}
# As Ocost says an invoice written in it: to a customer without a VAT ID.
WRITTEN: dict[str, Any] = {
    **SOLD,
    "number": "RE-2026-1",
    "buyer": {
        "name": "TOV Pryklad",
        "identifiers": [UA],
        "address": {"street": "Sadova 1", "city": "Kharkiv", "country": "UA"},
    },
    "sources": {"number": SURE, "issue_date": SURE},
    "totals": {"net": 1300, "tax": 0, "gross": 1300},
    "vat_breakdown": [{"rate": 0, "taxable_amount": 1300, "tax_amount": 0}],
}


def png(colour):
    held = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(held, "PNG")
    return held.getvalue()


@tagged("post_install", "-at_install")
class TestWritten(OlderCase):
    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        cls.connection.write({"customer_invoices": True, "make_partners": True})
        return res

    def write_invoice(self, name="RE-2026-1.pdf", **document):
        """One finalised in Ocost, as the feed tells it."""
        said = {**WRITTEN, "currency": self.company.currency_id.name, **document}
        file_id = self.ocost.upload(name, pdf(name), **said)
        self.ocost.events.pop()
        self.ocost.change(file_id, "file.created", made_in_ocost=True)
        return file_id

    def sync(self):
        self.run_job("fetch")
        self.run_job()
        self.run_job("fetch")

    def row(self, file_id):
        return self.env["ocost.file"].sudo().search([("ocost_id", "=", file_id)])

    def test_an_invoice_written_in_ocost(self):
        row = self.row_of_a_written_one()
        move = self.moves()
        self.assertEqual((move.id, move.move_type), (row.res_id, "out_invoice"))
        self.assertEqual((move.name, move.state), ("RE-2026-1", "draft"))
        self.assertEqual(move.amount_total, 1300)
        partner = move.partner_id
        self.assertEqual(
            (partner.name, partner.company_registry, partner.country_id.code),
            ("TOV Pryklad", "32855961", "UA"),
        )
        self.assertFalse(partner.vat)
        self.assertTrue(partner.customer_rank)
        self.write_invoice("RE-2026-2.pdf", number="RE-2026-2")
        self.sync()
        self.assertEqual(len(self.moves()), 2)
        self.assertEqual(self.moves().partner_id, partner, "found again")

    def row_of_a_written_one(self):
        file_id = self.write_invoice()
        self.sync()
        return self.row(file_id)

    def test_not_asked_for_it_stays_in_the_folder(self):
        self.connection.customer_invoices = False
        row = self.row_of_a_written_one()
        self.assertFalse(self.moves())
        self.assertTrue(row.aside)
        self.connection.customer_invoices = True
        self.sync()
        self.assertEqual(self.moves().id, row.res_id)

    def test_a_quote_written_in_ocost_is_stored(self):
        file_id = self.write_invoice("A-1.pdf", kind="quote", direction="unsure")
        self.sync()
        self.assertFalse(self.moves())
        self.assertTrue(self.row(file_id).aside)

    def test_one_from_before_this_version(self):
        """It was only stored, and Ocost said nothing of it."""
        self.connection.bills_since = "2026-01-01"
        file_id = self.write_invoice(direction="unsure")
        self.sync()
        row = self.row(file_id)
        self.assertFalse(row.kind or self.moves())
        self.assertTrue(row.old)
        self.ocost.documents[row.sha256]["direction"] = "outgoing"
        self.sync()
        self.assertFalse(self.moves(), "it isn't asked again by itself")
        here = pathlib.Path(__file__).parents[1]
        path = here / "migrations" / "1.3.0" / "post-written.py"
        runpy.run_path(str(path))["migrate"](self.env.cr, "19.0.1.2.0")
        self.env.invalidate_all()
        self.run_job()
        self.assertEqual(self.moves().id, row.res_id)
        self.assertEqual(row.kind, "invoice")

    def test_a_number_finds_only_its_own_country(self):
        partner = self.env["res.partner"].create(
            {
                "name": "Priklad s.r.o.",
                "company_registry": UA["value"],
                "country_id": self.env.ref("base.cz").id,
            }
        )
        self.connection.make_partners = False
        self.row_of_a_written_one()
        self.assertFalse(self.moves().partner_id)
        partner.country_id = self.env.ref("base.ua")
        self.write_invoice("RE-2026-2.pdf", number="RE-2026-2")
        self.sync()
        second = self.moves().filtered(lambda m: m.name == "RE-2026-2")
        self.assertEqual(second.partner_id, partner)

    def test_no_customer_by_a_misread_number_or_a_register_entry(self):
        for n, wrong in enumerate(
            ({**UA, "valid": False}, {**UA, "scheme": "COMMERCIAL_REGISTER"}), 1
        ):
            buyer = {**WRITTEN["buyer"], "identifiers": [wrong]}
            self.write_invoice(f"{n}.pdf", number=f"RE-2026-{n}", buyer=buyer)
        self.sync()
        self.assertEqual(len(self.moves()), 2)
        self.assertFalse(self.moves().partner_id)

    def test_a_new_customer_has_its_logo(self):
        self.ocost.logos["l-1"] = {"identifiers": [UA], "png": png("red")}
        self.row_of_a_written_one()
        self.assertTrue(self.moves().partner_id.image_1920)

    def look(self):
        """The next day's."""
        self.connection.logos_at = False
        self.run_job("fetch")

    def test_logos(self):
        Partner = self.env["res.partner"]
        bare, own = Partner.create(
            [
                {"name": "Keller", "vat": "DE111111117"},
                {"name": "Pryklad", "company_registry": UA["value"]},
            ]
        )
        own.write(
            {
                "country_id": self.env.ref("base.ua").id,
                "image_1920": base64.b64encode(png("blue")),
            }
        )
        theirs = own._ocost_picture()
        self.ocost.logos |= {
            "l-1": {"vat_id": "DE111111117", "png": png("red")},
            "l-2": {"identifiers": [UA], "png": png("red")},
        }
        self.look()
        red = bare._ocost_picture()
        self.assertTrue(red)
        self.assertEqual(own._ocost_picture(), theirs, "a person's own stays")
        self.assertFalse(self.sent(), "none goes to Ocost")
        # Another logo in Ocost takes the place of Ocost's own.
        self.ocost.logos["l-3"] = {**self.ocost.logos.pop("l-1"), "png": png("green")}
        self.run_job("fetch")
        self.assertEqual(bare._ocost_picture(), red, "once a day")
        self.look()
        self.assertNotEqual(bare._ocost_picture(), red)
        # Taken away by a person, it stays away.
        bare.image_1920 = False
        self.ocost.logos["l-4"] = self.ocost.logos.pop("l-3")
        self.look()
        self.assertFalse(bare.image_1920)

    def test_logos_switched_off(self):
        partner = self.env["res.partner"].create({"name": "K", "vat": "DE111111117"})
        self.ocost.logos["l-1"] = {"vat_id": "DE111111117", "png": png("red")}
        self.connection.partner_logos = False
        self.look()
        self.assertFalse(partner.image_1920)
        self.connection.partner_logos = True
        self.run_job("fetch")
        self.assertTrue(partner.image_1920)

from typing import Any
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.fields import Command
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.ocost.tests.common import OcostCase, pdf

from .test_bill import INVOICE, SURE

SOLD: dict[str, Any] = {
    **{k: v for k, v in INVOICE.items() if k not in ("currency", "totals")},
    "direction": "outgoing",
    "number": "RE-2026-017",
    "buyer": {
        "name": "Hotel Seeblick GmbH",
        "vat_id": "DE111111117",
        "address": {"street": "Seeweg 3", "postal_code": "78462", "city": "Konstanz"},
    },
    "seller": {"name": "Muster Handel GmbH"},
    "sources": {"number": SURE, "issue_date": SURE, "buyer.vat_id": SURE},
}


class OlderCase(OcostCase, AccountTestInvoicingCommon):
    @classmethod
    def start_ocost(cls):
        res = super().start_ocost()
        cls.company = cls.company_data["company"]
        cls.connection.company_id = cls.company
        cls.connection.instance = cls.connection._this_instance()
        cls.env.transaction.invalidate_ormcache()
        for use in ("purchase", "sale"):
            tax = cls.env["account.tax"].create(
                {
                    "name": f"19% {use}",
                    "amount": 19,
                    "type_tax_use": use,
                    "company_id": cls.company.id,
                }
            )
            cls.company[f"account_{use}_tax_id"] = tax
        return res

    def before(self, name="Old.pdf", **document):
        """A file that was in Ocost before the two were connected."""
        said: dict[str, Any] = {
            **INVOICE,
            "totals": {"net": 100, "tax": 19, "gross": 119},
            "vat_breakdown": [{"rate": 19, "taxable_amount": 100, "tax_amount": 19}],
            "currency": self.company.currency_id.name,
            **document,
        }
        file_id = self.ocost.upload(name, pdf(name), **said)
        self.ocost.files[file_id]["created_at"] = "2025-06-01T10:00:00Z"
        self.ocost.events.clear()
        self.connection.list_until = False
        self.run_job("fetch")
        self.run_job()
        return self.env["ocost.file"].sudo().search([("ocost_id", "=", file_id)])

    def moves(self):
        return self.env["account.move"].search(
            [("company_id", "=", self.company.id), ("move_type", "!=", "entry")]
        )


@tagged("post_install", "-at_install")
class TestOlder(OlderCase):
    def again(self, **settings):
        self.connection.write(settings)
        self.run_job()
        self.run_job("fetch")
        self.run_job()

    def test_only_from_the_day_the_settings_say(self):
        row = self.before()
        early = self.before("Early.pdf", number="R-1", issue_date="2025-12-31")
        self.assertTrue(row.old)
        self.assertFalse(row._on_record(), "as ever without the setting")
        self.again(bills_since="2026-01-01")
        self.assertEqual(row.res_model, "account.move")
        self.assertFalse(early._on_record())
        move = self.moves()
        self.assertEqual((move.id, move.state), (row.res_id, "draft"))
        self.assertEqual((move.ref, move.amount_total), ("R-20884", 119))
        self.assertEqual(
            move.invoice_line_ids.tax_ids, self.company.account_purchase_tax_id
        )
        self.assertEqual(move.message_main_attachment_id.id, row.attachment)
        self.assertFalse(move.partner_id, "no partner is made unasked")

    def test_twice_makes_nothing_new(self):
        self.connection.write({"bills_since": "2026-01-01", "make_partners": True})
        row = self.before()
        move, partner = self.moves(), self.moves().partner_id
        self.assertEqual(move.id, row.res_id, "one that comes after the setting too")
        self.again(bills_since="2025-01-01")
        self.again(bills_since="2026-01-01", customer_invoices=True)
        self.run_job("compare")
        self.run_job("fetch")
        self.run_job()
        self.assertEqual(self.moves(), move)
        found = self.env["res.partner"].search([("vat", "=", partner.vat)])
        self.assertEqual(found, partner)
        scan = self.before("Scan.pdf")
        self.assertEqual(scan.res_id, move.id, "the same invoice, another file")
        self.assertEqual(self.moves(), move)
        copy = self.before("Copy.pdf", possible_duplicate_of="d-1", number="R-2")
        self.assertFalse(copy._on_record())

    def test_a_deleted_draft_stays_deleted_and_its_file_stays(self):
        self.connection.bills_since = "2026-01-01"
        row = self.before()
        self.moves().unlink()
        for job in ("send", "fetch", "send"):
            self.run_job(job)
        self.assertIn(row.ocost_id, self.ocost.files)
        self.assertFalse(row._on_record())
        self.assertTrue(self.env["ir.attachment"].browse(row.attachment).exists())
        self.again(bills_since="2025-01-01")
        self.assertFalse(self.moves())

    def test_a_missing_supplier(self):
        self.connection.write({"bills_since": "2026-01-01", "make_partners": True})
        self.before(seller={**INVOICE["seller"], "address": {"city": "Ulm"}})
        partner = self.moves().partner_id
        self.assertEqual(
            (partner.name, partner.vat, partner.city, partner.company_id),
            ("Baustoff Keller GmbH", "DE111111117", "Ulm", self.company),
        )
        self.assertTrue(partner.supplier_rank)
        self.assertEqual(partner.country_id.code, "DE")
        self.before("B.pdf", number="R-2")
        self.assertEqual(len(self.moves()), 2)
        self.assertEqual(self.moves().partner_id, partner)
        partner.active = False
        self.before("C.pdf", number="R-3")
        third = self.moves().filtered(lambda m: m.ref == "R-3")
        self.assertFalse(third.partner_id, "somebody put it into the archive")

    def test_no_supplier_without_a_sure_vat_id(self):
        self.connection.write({"bills_since": "2026-01-01", "make_partners": True})
        self.before(seller={"name": "Keller"})
        refused = patch.object(
            type(self.env["res.partner"]), "create", side_effect=ValidationError("VAT")
        )
        with refused:  # As Odoo's own check of VAT IDs does.
            self.before("B.pdf", number="R-2")
        self.before("C.pdf", number="R-3", sources={"seller.vat_id": {}})
        self.assertEqual(len(self.moves()), 3)
        self.assertFalse(self.moves().partner_id)

    def test_a_customer_invoice_keeps_its_number(self):
        row = self.before(**SOLD)
        self.again(bills_since="2026-01-01")
        self.assertFalse(row._on_record(), "not asked for")
        self.again(customer_invoices=True, make_partners=True)
        move = self.moves()
        self.assertEqual((move.move_type, move.state), ("out_invoice", "draft"))
        self.assertEqual((move.name, move.amount_total), ("RE-2026-017", 119))
        self.assertEqual(move.partner_id.name, "Hotel Seeblick GmbH")
        self.assertEqual(move.partner_id.city, "Konstanz")
        self.assertTrue(move.partner_id.customer_rank)
        self.before("Scan.pdf", **SOLD)
        self.assertEqual(self.moves(), move)
        move.action_post()
        self.assertEqual(move.name, "RE-2026-017")

    def test_a_number_of_another_year(self):
        """Odoo refuses to confirm it: it never gets another number unseen."""
        self.connection.write(
            {
                "bills_since": "2026-01-01",
                "customer_invoices": True,
                "make_partners": True,
            }
        )
        self.before(**{**SOLD, "number": "RE-2025-017"})
        move = self.moves()
        self.assertEqual(move.name, "RE-2025-017")
        with self.assertRaises(ValidationError):
            move.action_post()

    def test_a_new_customer_invoice(self):
        self.connection.customer_invoices = True
        self.ocost.upload(
            "New.pdf",
            pdf("new"),
            **SOLD,
            currency=self.company.currency_id.name,
            totals={"gross": 119},
            vat_breakdown=[{"rate": 19, "taxable_amount": 100}],
        )
        self.run_job("fetch")
        self.run_job()
        self.assertEqual(self.moves().name, "RE-2026-017")
        self.assertEqual(self.moves().amount_total, 119)
        tax = self.moves().invoice_line_ids.tax_ids
        self.assertEqual(tax, self.company.account_sale_tax_id)

    def test_an_invoice_somebody_wrote_in_odoo(self):
        mine = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": self.partner.id,
                "invoice_date": "2026-11-12",
                "invoice_line_ids": [Command.create({"name": "x", "price_unit": 1})],
            }
        )
        mine.action_post()
        self.connection.write({"bills_since": "2026-01-01", "customer_invoices": True})
        row = self.before(**{**SOLD, "number": mine.name})
        self.assertEqual(row.res_id, mine.id)
        self.assertEqual((self.moves(), mine.amount_untaxed), (mine, 1))

    def test_a_credit_note_printed_with_a_minus(self):
        self.connection.bills_since = "2026-01-01"
        self.before(
            kind="credit_note",
            totals={"gross": -119},
            vat_breakdown=[{"rate": 19, "taxable_amount": -100}],
        )
        move = self.moves()
        self.assertEqual((move.move_type, move.amount_total), ("in_refund", 119))

    def test_a_currency_that_is_off_has_no_amounts(self):
        """In the company's own they would be wrong."""
        self.env.ref("base.JPY").active = False
        self.connection.bills_since = "2026-01-01"
        self.before(currency="JPY")
        self.assertFalse(self.moves().invoice_line_ids)

    def test_a_currency_without_a_rate_says_so(self):
        """Odoo counts one yen as one of the company's own."""
        yen = self.env.ref("base.JPY")
        yen.active = True
        yen.rate_ids.unlink()
        self.connection.bills_since = "2026-01-01"
        self.before(currency="JPY")
        move = self.moves()
        self.assertEqual((move.currency_id, move.amount_total), (yen, 119))
        self.assertIn("no exchange rate", " ".join(move.message_ids.mapped("body")))
        yen.rate_ids = [
            Command.create({"rate": 160, "company_id": self.company.root_id.id})
        ]
        self.before("B.pdf", currency="JPY", number="R-2")
        second = self.moves().filtered(lambda m: m.ref == "R-2")
        said = " ".join(second.message_ids.mapped("body"))
        self.assertNotIn("no exchange rate", said)

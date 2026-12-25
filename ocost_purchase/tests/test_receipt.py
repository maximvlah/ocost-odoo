from odoo.fields import Command
from odoo.tests import tagged

from odoo.addons.ocost.tests.common import OcostCase, pdf


@tagged("post_install", "-at_install")
class TestReceipt(OcostCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        product = cls.env["product.product"].create(
            {"name": "Cement, 25 kg bag", "is_storable": True}
        )
        line = {"product_id": product.id, "product_qty": 100, "price_unit": 8.4}
        cls.order = cls.env["purchase.order"].create(
            {"partner_id": cls.partner.id, "order_line": [Command.create(line)]}
        )
        cls.order.button_confirm()
        cls.receipt = cls.order.picking_ids

    def place(self, name, **document):
        self.ocost.upload(name, pdf(name), **document)
        self.run_job("fetch")
        line = self.env["ocost.file"].search([("name", "=", name)])
        return self.env[line.res_model].browse(line.res_id)

    def test_a_delivery_note_goes_on_its_receipt(self):
        where = self.place(
            "L-5520.pdf", kind="delivery_note", order_references=[self.order.name]
        )
        self.assertEqual(where, self.receipt)

    def test_by_what_ocost_says_it_belongs_to(self):
        named = [
            {"record": {"ref": f"purchase.order,{self.order.id}"}, "why": "order"},
            {"record": {"ref": f"stock.picking,{self.receipt.id}"}, "why": "number"},
        ]
        where = self.place("L-1.pdf", kind="delivery_note", belongs_to=named)
        self.assertEqual(where, self.receipt)
        where = self.place("AB-1.pdf", kind="order_confirmation", belongs_to=named)
        self.assertEqual(where, self.order)

    def test_a_confirmation_goes_on_its_order(self):
        where = self.place(
            "AB-9.pdf", kind="order_confirmation", order_reference=self.order.name
        )
        self.assertEqual(where, self.order)

    def test_another_suppliers_number_is_no_match(self):
        self.partner.vat = "DE111111117"
        where = self.place(
            "L-7.pdf",
            kind="delivery_note",
            order_reference=self.order.name,
            seller={"name": "Somebody", "vat_id": "DE222222220"},
        )
        self.assertNotIn(where._name, ("stock.picking", "purchase.order"))

    def test_else_into_the_list(self):
        where = self.place("L-8.pdf", kind="delivery_note", order_reference="P99999")
        self.assertNotIn(where._name, ("stock.picking", "purchase.order"))

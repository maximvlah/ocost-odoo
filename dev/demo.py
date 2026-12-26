# Run in `odoo shell` (dev/demo.sh): the made-up company the files belong to.
# ruff: noqa: F821
import json
import pathlib

folder = pathlib.Path("/addons/out/demo")
files = json.loads((folder / "files.json").read_text("utf-8"))
env = env(context={**env.context, "lang": "en_US"})
env["res.lang"]._activate_lang("de_DE")
company = env.ref("base.main_company")
company.write({"name": "Muster Handel GmbH", "vat": "DE123456788"})
Partner, vats = (
    env["res.partner"],
    {
        "Baustoff Keller GmbH": "DE111111117",
        "Aufzug West KG": "DE222222220",
        "Nordlager GmbH": "DE333333339",
        "Seiltechnik West": False,
        "Example Cloud Inc.": False,
    },
)
partners = {
    name: Partner.search([("name", "=", name)], limit=1)
    or Partner.create({"name": name, "vat": vat, "is_company": True})
    for name, vat in vats.items()
}
Product = env["product.product"]
products = {
    name: Product.search([("name", "=", name)], limit=1)
    or Product.create({"name": name, "is_storable": True, "standard_price": price})
    for name, price in {"Cement, 25 kg bag": 8.4, "Rope, 12 mm": 4.2}.items()
}


def order(partner, product, quantity):
    found = env["purchase.order"].search([("partner_id", "=", partner.id)], limit=1)
    if not found:
        line = {"product_id": product.id, "product_qty": quantity}
        found = env["purchase.order"].create(
            {"partner_id": partner.id, "order_line": [(0, 0, line)]}
        )
        found.button_confirm()
    return found


def dollars(partner, ref):
    usd = env.ref("base.USD")
    usd.active = True
    line = {"name": "Hosting", "price_unit": 1240}
    found = env["account.move"].search([("ref", "=", ref)], limit=1)
    return found or env["account.move"].create(
        {
            "move_type": "in_invoice",
            "partner_id": partner.id,
            "currency_id": usd.id,
            "ref": ref,
            "invoice_date": "2026-11-05",
            "invoice_line_ids": [(0, 0, line)],
        }
    )


def bill(partner):
    found = env["account.move"].search(
        [("partner_id", "=", partner.id), ("move_type", "=", "in_invoice")], limit=1
    )
    line = {"name": "Wartung Personenaufzug, III. Quartal", "price_unit": 1079}
    return found or env["account.move"].create(
        {
            "move_type": "in_invoice",
            "partner_id": partner.id,
            "ref": "2025-0113",
            "invoice_date": "2025-09-30",
            "invoice_line_ids": [(0, 0, line)],
        }
    )


keller = order(partners["Baustoff Keller GmbH"], products["Cement, 25 kg bag"], 100)
rope = order(partners["Seiltechnik West"], products["Rope, 12 mm"], 40)
for file in files:
    kind, _, name = (file["where"] or "").partition(":")
    if kind == "partner":
        record = partners[name]
    elif kind == "receipt":
        record = rope.picking_ids[0]
    elif kind == "bill":
        record = bill(partners[name])
    elif kind == "dollars":
        record = dollars(partners[name], file["name"])
    elif kind == "order":
        record = order(partners[name], products["Rope, 12 mm"], 1)
    elif kind == "product":
        record = products[name].product_tmpl_id
    elif kind == "employee" and "hr.employee" in env:
        record = env["hr.employee"].search([], limit=1)
    else:
        continue
    on_record = [("res_model", "=", record._name), ("res_id", "=", record.id)]
    if not env["ir.attachment"].search([*on_record, ("name", "=", file["name"])]):
        env["ir.attachment"].create(
            {
                "name": file["name"],
                "raw": (folder / file["name"]).read_bytes(),
                "res_model": record._name,
                "res_id": record.id,
            }
        )
env.cr.commit()
print("ORDER", keller.name)

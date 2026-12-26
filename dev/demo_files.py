"""The demo's files: made-up documents in German and English, some of them
scans (a picture of a page, without any text in it), and what they say for
the small Ocost. `demo_files.py <folder>`."""

import hashlib
import io
import json
import pathlib
import random
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

FONT = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
SURE = {"confidence": "checked"}


def invoice(seller, vat, number, day, due, gross, **more):
    paths = ("number", "issue_date", "due_date", "seller.vat_id", "currency")
    return {
        "kind": "invoice",
        "direction": "incoming",
        "seller": {"name": seller, "vat_id": vat},
        "number": number,
        "issue_date": day,
        "due_date": due,
        "currency": "EUR",
        "totals": {"gross": gross},
        "sources": dict.fromkeys(paths, SURE),
        **more,
    }


# (name, is it a scan, on which record, its document, its pages)
FILES = [
    (
        "Wartungsvertrag_AW-118.pdf",
        False,
        "partner:Aufzug West KG",
        {
            "kind": "contract",
            "number": "AW-118",
            "seller": {"name": "Aufzug West KG"},
            "issue_date": "2024-03-03",
        },
        [
            "Aufzug West KG\nMaintenance contract AW-118\nbetween Aufzug West KG and Muster Handel GmbH",
            "2. Scope\nThe yearly lift maintenance covers both lifts in building B.\nSpare parts are charged at cost.",
        ],
    ),
    (
        "Technikmappe_Haus_B.pdf",
        True,
        "receipt:Seiltechnik West",
        {
            "kind": "delivery_note",
            "seller": {"name": "Seiltechnik West"},
            "issue_date": "2025-12-20",
        },
        [
            "Seiltechnik West\nTechnische Unterlagen Haus B",
            "Übersicht der Anlagen",
            "Prüfbuch, Seite 3",
            "Lieferschein\nFahrstuhl: Ersatzteile geliefert und eingebaut.\nSeil 12 mm, 40 m",
        ],
    ),
    (
        "INV-2201.pdf",
        False,
        "dollars:Example Cloud Inc.",
        {
            **invoice(
                "Example Cloud Inc.", None, "INV-2201", "2026-11-05", "2026-12-05", 1240
            ),
            "currency": "USD",
        },
        [
            "Example Cloud Inc.\nInvoice INV-2201\nHosting, November 2026\nTotal 1,240.00 USD"
        ],
    ),
    (
        "INV-2188.pdf",
        False,
        "dollars:Example Cloud Inc.",
        {
            **invoice(
                "Example Cloud Inc.", None, "INV-2188", "2026-10-05", "2026-11-05", 1190
            ),
            "currency": "USD",
        },
        [
            "Example Cloud Inc.\nInvoice INV-2188\nHosting, October 2026\nTotal 1,190.00 USD"
        ],
    ),
    (
        "RE-2025-0113.pdf",
        False,
        "bill:Aufzug West KG",
        invoice(
            "Aufzug West KG",
            "DE222222220",
            "2025-0113",
            "2025-09-30",
            "2025-10-30",
            1284,
        ),
        [
            "Aufzug West KG\nRechnung 2025-0113\nWartung Personenaufzug, III. Quartal\n1.284,00 EUR"
        ],
    ),
    (
        "Mietvertrag_Lager_Nord.pdf",
        False,
        "partner:Nordlager GmbH",
        {
            "kind": "contract",
            "seller": {"name": "Nordlager GmbH"},
            "issue_date": "2023-07-01",
        },
        [
            "Nordlager GmbH\nMietvertrag Lager Nord",
            "§ 9 Kündigung\nDer Vertrag kann mit einer Frist von sechs Monaten zum Quartalsende gekündigt werden.",
        ],
    ),
    (
        "Offer_Nordlager.pdf",
        False,
        "order:Nordlager GmbH",
        {
            "kind": "quote",
            "seller": {"name": "Nordlager GmbH"},
            "issue_date": "2026-10-28",
        },
        [
            "Nordlager GmbH\nOffer: 400 pallet places, heated warehouse\nNotice period three months"
        ],
    ),
    (
        "Datenblatt_Zement.pdf",
        False,
        "product:Cement, 25 kg bag",
        {"kind": "other", "issue_date": "2025-01-15"},
        [
            "Baustoff Keller GmbH\nTechnical data sheet\nCement CEM II, 25 kg bag, store dry, use within 6 months"
        ],
    ),
    (
        "Personalausweis_Kopie.pdf",
        True,
        "employee",
        {"kind": "other"},
        ["Never to leave Odoo: lift maintenance"],
    ),
]
# What arrives in Ocost later.
ARRIVES = [
    (
        "R-20884.pdf",
        True,
        None,
        invoice(
            "Baustoff Keller GmbH",
            "DE111111117",
            "R-20884",
            "2026-11-12",
            "2026-12-12",
            1515,
        ),
        [
            "Baustoff Keller GmbH\nRechnung R-20884\n100 Sack Zement 25 kg, Baustahlmatte Q188\n1.515,00 EUR"
        ],
    ),
    (
        "Lieferschein_L-5520.jpg",
        True,
        None,
        {
            "kind": "delivery_note",
            "number": "L-5520",
            "seller": {"name": "Baustoff Keller GmbH"},
            "issue_date": "2026-11-10",
            "order_references": ["@keller"],
        },
        [
            "Baustoff Keller GmbH\nLieferschein L-5520\nZement 25 kg: 96 Sack, 4 torn, taken back"
        ],
    ),
    (
        "Grundriss_Turm_B.pdf",
        False,
        None,
        {"kind": "other", "issue_date": "2026-11-02"},
        ["Tower B\nFloor plan, lift shaft and machine room"],
        [{"id": "p-1", "name": "Tower B", "kind": "project"}],
    ),
    (
        "Letter of 9 November.pdf",
        False,
        None,
        {"kind": "other", "issue_date": "2026-11-09"},
        ["City of Musterstadt\nRoadworks in front of your warehouse from 1 December"],
    ),
]


def picture(text, seed):
    """A page as a scanner gives it: a little crooked and grey."""
    page = Image.new("L", (1240, 1754), 250)
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype(FONT, 34)
    draw.multiline_text((130, 160), text, 30, font=font, spacing=22)
    turned = page.rotate(random.Random(seed).uniform(-1.2, 1.2), fillcolor=246)
    return turned.filter(ImageFilter.GaussianBlur(0.7))


def written(pages):
    held = io.BytesIO()
    paper = canvas.Canvas(held, pagesize=A4, invariant=True)
    for text in pages:
        for i, line in enumerate(text.split("\n")):
            paper.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 13)
            paper.drawString(70, 770 - i * 24, line)
        paper.showPage()
    paper.save()
    return held.getvalue()


def scanned(name, pages):
    pictures = [picture(text, name + str(i)) for i, text in enumerate(pages)]
    held = io.BytesIO()
    if name.endswith(".jpg"):
        pictures[0].save(held, "JPEG", quality=70)
    else:
        pictures[0].save(
            held, "PDF", save_all=True, append_images=pictures[1:], resolution=150
        )
    return held.getvalue()


if __name__ == "__main__":
    folder = pathlib.Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    texts, listed = {}, []
    for name, scan, where, document, pages, *folders in FILES + ARRIVES:
        content = scanned(name, pages) if scan else written(pages)
        (folder / name).write_bytes(content)
        sha256 = hashlib.sha256(content).hexdigest()
        texts[sha256] = {
            "pages": [p.replace("\n", " · ") for p in pages],
            "document": document,
            "folders": folders[0] if folders else [],
        }
        listed.append({"name": name, "where": where, "sha256": sha256})
    (folder / "texts.json").write_text(json.dumps(texts), "utf-8")
    (folder / "files.json").write_text(json.dumps(listed), "utf-8")

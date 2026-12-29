import logging
import re
import time
from collections.abc import Collection, Iterator, Sequence
from datetime import date
from typing import Any

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.osv.expression import AND, FALSE_DOMAIN, OR
from odoo.tools import format_amount, format_date

from ..client import Json, OcostError
from .scope import OWN

_logger = logging.getLogger(__name__)

SHOWN = 40
PAGE = 50
BUDGET = 8  # Seconds a person waits for one business, however slow it is.
DEEPEST = 250  # The furthest Ocost pages.
# What a record is, for a file Ocost only made searchable.
KIND_OF_RECORD = {
    "bill": "invoice",
    "customer_invoice": "invoice",
    "refund": "credit_note",
    "purchase_order": "order",
    "sales_order": "order",
    "receipt": "delivery_note",
    "delivery": "delivery_note",
}
# A sum with its cents ("1.284,00 €"), no part of a number, a day or a version.
SUM = re.compile(
    r"(?<!\w)(?<!\w[.,/-])(\d{1,3}(?:[.,' ]\d{3})+|\d+)[.,](\d{2})(?!\w|[.,/-]\d)"
    r"(?:\s?(?:€|EUR\b|Euro\b))?",
    re.IGNORECASE,
)
LEADERS = re.compile(r"(?:\s*[.·_…-]){4,}\s*")  # "Total ............ 48.60"
# Ocost's families of goods and services, by the ECLASS segments in each.
FAMILIES = {
    "elektro": "27",
    "it": "19",
    "buero": "24",
    "moebel": "50",
    "werkzeug": "21",
    "teile": "23 35 37 51",
    "maschinen": "17 36 18 33",
    "bau": "22",
    "fahrzeug": "28 44",
    "schutz": "40 46",
    "hilfsstoff": "30",
    "chemie": "31 32 38 39",
    "medizin": "34 42 45 47",
    "verpackung": "20",
    "energie": "26",
    "wartung": "15",
    "dienst": "13 14 25 41",
    "haushalt": "16 29 48",
    "sonst": "43 49 90",
}
# What a file is, by its media type; anything else is another file.
FORMATS = (
    ("pdf", r"application/pdf"),
    ("image", r"image/"),
    ("word", r"application/(msword|.*wordprocessingml|.*opendocument\.text)"),
    ("excel", r"text/csv|application/(.*ms-excel|.*spreadsheet)"),
    ("xml", r"(application|text)/xml"),
    ("archive", r"application/.*(zip|rar|7z|tar)"),
)
# The filters by an id of Ocost's, and what it calls their values.
BY_ID = {
    "project": "projects",
    "site": "sites",
    "cost_center": "cost_centers",
    "uploader": "uploaders",
}
# The filters Odoo's own books decide: Ocost is never asked about the bank.
BOOKS = ("bank", "paid_by")
BILLED = ["invoice", "invoice_correction", "credit_note", "tax_invoice", "receipt"]
Wanted = dict[str, Any]  # kind, partner, since and until, or none of them
Result = dict[str, Any]  # one document as the page shows it
# What a sentence can say that a person can also set themselves.
SAID = ("gross", "currency", "due", "direction", "status", "account")
# Where the page lists a result, by why it is one: it is what was asked for, it
# has the words, or it says something like them.
GROUPS = ("fits", "holds", "similar")
HOLDS = ("name", "text", "fact", "part", "form")
# What Ocost understood of a sentence, one thing each: its field and values.
Part = dict[str, Any]
BY_NAME = ("account.move", "purchase.order", "sale.order", "stock.picking")
BY_NAME += ("res.partner", "product.template", "project.project")


class ResPartner(models.Model):
    _inherit = "res.partner"

    ocost_connected = fields.Boolean(compute="_compute_ocost_connected")

    def _compute_ocost_connected(self):
        self.ocost_connected = bool(self.env["ocost.connection"]._running())

    def action_ocost_documents(self):
        self.ensure_one()
        action = self.env["ir.actions.actions"]._for_xml_id("ocost.action_search")
        return {
            **action,
            "context": {"ocost_partner": [self.id, self.display_name]},
        }


class OcostConnection(models.Model):
    """The search, as the person who asks: Ocost finds, Odoo decides."""

    _inherit = "ocost.connection"

    @api.model
    def _kinds(self) -> dict[str, str]:
        return {
            "invoice": self.env._("Invoice"),
            "credit_note": self.env._("Credit note"),
            "invoice_correction": self.env._("Corrected invoice"),
            "receipt": self.env._("Receipt"),
            "pro_forma": self.env._("Pro forma"),
            "delivery_note": self.env._("Delivery note"),
            "order": self.env._("Order"),
            "order_confirmation": self.env._("Order confirmation"),
            "quote": self.env._("Quote"),
            "contract": self.env._("Contract"),
            "statement": self.env._("Statement"),
            "payment_reminder": self.env._("Reminder"),
            "tax_invoice": self.env._("Tax invoice"),
            "other": self.env._("Document"),
        }

    @api.model
    def _choices(self) -> dict[str, dict[str, str]]:
        """The filters with values to choose from, as Ocost's Files has them.
        How a bill was paid is offered to who may see bills and journals."""
        books: dict[str, dict[str, str]] = {}
        journals = self.env.get("account.journal")
        if journals is not None and all(
            m.has_access("read") for m in (journals, self.env["account.move"])
        ):
            paid_by = journals.search(
                [
                    ("type", "in", ("bank", "cash", "credit")),
                    ("company_id", "in", self.env.companies.ids),
                ]
            )
            books = {
                "bank": {
                    "with": self.env._("Paid by a bank booking"),
                    "without": self.env._("Without a bank booking"),
                },
                "paid_by": {str(j.id): j.display_name for j in paid_by},
            }
        return {
            **books,
            "format": {
                "pdf": self.env._("PDF"),
                "image": self.env._("Image"),
                "word": self.env._("Word"),
                "excel": self.env._("Excel"),
                "xml": self.env._("XML / e-invoice"),
                "archive": self.env._("Archive"),
                "other": self.env._("Another format"),
            },
            "origin": {
                "email": self.env._("By email"),
                "upload": self.env._("Uploaded"),
                "folder": self.env._("Folder on a computer"),
                "photo": self.env._("Photo from the phone"),
                "api": self.env._("From Odoo or another system"),
            },
            "direction": {
                "incoming": self.env._("From suppliers"),
                "outgoing": self.env._("To customers"),
            },
            "status": {"open": self.env._("Not paid"), "paid": self.env._("Paid")},
            "vat": {
                "charged": self.env._("with VAT"),
                "none": self.env._("without VAT"),
                "reverse_charge": self.env._("Reverse charge"),
            },
            "missing": {
                "number": self.env._("Number is missing"),
                "date": self.env._("Date is missing"),
                "company": self.env._("Supplier is missing"),
            },
            "category": {
                "elektro": self.env._("Electrical"),
                "it": self.env._("IT & media"),
                "buero": self.env._("Office"),
                "moebel": self.env._("Furniture"),
                "werkzeug": self.env._("Tools"),
                "teile": self.env._("Parts & fasteners"),
                "maschinen": self.env._("Machines & plants"),
                "bau": self.env._("Construction"),
                "fahrzeug": self.env._("Vehicles"),
                "schutz": self.env._("Safety & clothing"),
                "hilfsstoff": self.env._("Consumables"),
                "chemie": self.env._("Chemicals & lab"),
                "medizin": self.env._("Medical & care"),
                "verpackung": self.env._("Packaging"),
                "energie": self.env._("Energy & raw materials"),
                "wartung": self.env._("Maintenance"),
                "dienst": self.env._("Services"),
                "haushalt": self.env._("Food & household"),
                "sonst": self.env._("Other goods"),
            },
        }

    @api.model
    def _only_employees(self):
        if not self.env.user._is_internal():
            raise AccessError(self.env._("Only employees search here."))

    @api.model
    @api.readonly
    def search_info(self) -> Json:
        """What the search page needs before the first question."""
        self._only_employees()
        choices = {name: list(of.items()) for name, of in self._choices().items()}
        currencies = self.env["res.currency"].search([]).mapped("name")
        partners = self.env["res.partner"]
        countries = self.env["res.country"]
        if partners.has_access("read"):
            [[countries]] = partners._read_group([], [], ["country_id:recordset"])
        return {
            "connected": bool(self._mine()),
            "admin": self.env.user.has_group("base.group_system"),
            "kinds": list(self._kinds().items()),
            "choices": {
                **choices,
                "currency": [(code, code) for code in currencies],
                "country": [(c.code, c.name) for c in countries.sorted("name")],
            },
        }

    @api.model
    @api.readonly
    def search_choices(self) -> dict[str, list]:
        """The projects, sites, cost centres and people of Ocost a search can be
        narrowed to, each only for who may open one of its documents here."""
        self._only_employees()
        choices: dict[str, list] = {field: [] for field in BY_ID}
        for connection in self._mine():
            try:
                offered = connection._client().search_choices()
            except OcostError as e:
                _logger.info("Ocost: no choices for the filters (%s)", e.kind)
                continue
            lists = {f: offered.get(name) or [] for f, name in BY_ID.items()}
            ids = {i for of in lists.values() for x in of for i in x["files"]}
            # sudo: which file is which attachment; whose they are is checked.
            rows = (
                self.env["ocost.file"]
                .sudo()
                .search(
                    [
                        ("connection_id", "=", connection.id),
                        ("withdrawn", "=", False),
                        ("attachment", "!=", False),
                        ("ocost_id", "in", list(ids)),
                    ]
                )
            )
            readable = self._readable([row.attachment for row in rows])
            opens = {row.ocost_id for row in rows if row.attachment in readable}
            for field, of in lists.items():
                choices[field] += [
                    (x["id"], x["name"]) for x in of if opens & {*x["files"]}
                ]
        return choices

    @api.model
    def _mine(self):
        """The connections of the companies the person works in just now."""
        found = self.browse()
        for company in self.env.companies:
            found |= self._for_company(company)
        # sudo: who asks may not read the connection, only be answered by it.
        return found.sudo().filtered(lambda c: c.state == "on")

    @api.model
    @api.readonly
    def search_documents(
        self,
        query,
        kind=None,
        partner_id=None,
        since=None,
        until=None,
        shown=SHOWN,
        read=False,
        off=(),
        more=None,
    ):
        """Documents by what they say, only those this person may open in
        Odoo. How many fell away is never said. With `read` the question is
        read as a sentence, what it asks for told back (`_told`); `off`:
        what of that was taken off. `more`: further filters (`_set`). Where
        nothing fits, `without`: how many this person has without each part of
        the sentence. `events`: the fairs asked for."""
        self._only_employees()
        query = (query or "").strip()[:200]
        shown = min(max(int(shown), 1), DEEPEST)
        wanted = {
            "kind": kind or None,
            "partner": self.env["res.partner"]
            .browse(int(partner_id) if partner_id else ())
            .exists(),
            "since": fields.Date.to_date(since) or None,
            "until": fields.Date.to_date(until) or None,
        }
        wanted["partner"].check_access("read")
        params, own = self._set(more or {})
        told = self._told(own) if own else {}
        if not query and not own and wanted["partner"]:
            return {"results": self._latest(wanted, shown), "offline": False}
        if not query and not own and not any(wanted.values()):
            return {"results": [], "offline": False}
        # What a person set themselves goes before what their sentence says.
        off = {*off, *(p["field"] for p in own if p["field"] in SAID)}

        def ask(off: Collection[str]) -> list[Json]:
            answers = []
            for connection in self._mine():
                try:
                    answers.append(
                        self._ask(
                            connection, query, wanted, shown, read, off, params, own
                        )
                    )
                except OcostError as e:
                    _logger.info("Ocost: a search wasn't answered (%s)", e.kind)
            return answers

        answers = ask(off)
        results: list[list[Result]] = [a["results"] for a in answers]
        asked: list[Part] = next((a["parts"] for a in answers if a["parts"]), [])
        if not answers:
            hits = (
                self._by_name(query, wanted, shown, own)
                if query
                else self._latest(wanted, shown, own)
            )
            return {"results": hits, "offline": True, **told}
        if not query and wanted["partner"]:
            # What Ocost only made searchable, by the partner's records.
            held = {r["id"] for hits in results for r in hits}
            latest = self._latest(wanted, shown, own)
            results.append([r for r in latest if r["id"] not in held])
        # Several companies: each one's best, in turn.
        merged = [
            hits[i]
            for i in range(max(map(len, results)))
            for hits in results
            if i < len(hits)
        ]
        if asked or own:
            told = self._told([*asked, *own])
        best = sorted(merged, key=self._behind)[:shown]
        without = []
        if not best:
            hidden = [field for a in answers for field in a["without"]]
            for field in list(dict.fromkeys(hidden))[:3]:
                part = next((p for p in asked if p["field"] == field), None)
                # Counted here: Ocost's own number would tell of files this
                # person may not open.
                count = sum(len(a["results"]) for a in ask({*off, field}))
                if part and count and (text := self._word(part, None)):
                    without.append({"field": field, "text": text, "count": count})
        return {
            "results": best,
            "offline": False,
            "words": self._left_to_find(query, asked),
            "without": without,
            "events": [event for a in answers for event in a["events"]],
            **told,
        }

    @api.model
    def _behind(self, result: Result) -> tuple[int, float]:
        """How far from the best match, group by group; one found by its filters
        alone, or by an Ocost that doesn't say, stays where it was listed."""
        score = 1 if result["score"] is None else result["score"]
        return GROUPS.index(result["group"]), 1 - score

    @api.model
    def _set(self, more: Json) -> tuple[Json, list[Part]]:
        """The further filters a person set: as Ocost asks for them, and as the
        parts of a sentence that says the same, with the `keys` each is of."""
        choices, params, parts = self._choices(), {}, []

        def part(field: str, **has: Any) -> None:
            keys = [k for k in has if k in more] or [field]
            parts.append({"field": field, "keys": keys, **has})

        def span(field: str, low: str, high: str, value: Any) -> None:
            has = {k: value(more[k]) for k in (low, high) if more.get(k)}
            if has:
                params.update(has)
                part(field, **has)

        for field, code in (
            ("currency", r"[A-Z]{3}"),
            ("country", r"[A-Z]{2}"),
            ("account", r"[0-9]{4}"),
            *((field, r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}") for field in BY_ID),
        ):
            if re.fullmatch(code, str(more.get(field) or "")):
                params[field] = more[field]
                part(field, values=[more[field]])
        span("gross", "gross_min", "gross_max", float)
        span("due", "due_since", "due_until", self._day)
        span("ends", "ends_since", "ends_until", self._day)
        for field, names in choices.items():
            if (value := more.get(field)) in names:
                if field not in BOOKS:
                    params[field] = value
                part(field, values=[value])
        if family := params.get("category"):
            params["category"] = [f"{x}000000" for x in FAMILIES[family].split()]
        if more.get("discount"):
            params["discount"] = "true"
            part("discount")
        return params, parts

    @api.model
    def _day(self, value: str) -> str:
        return date.fromisoformat(value).isoformat()

    def _narrowed(self, wanted: Wanted) -> dict[str, str]:
        """What the person narrowed the search by, as Ocost asks for it."""
        narrowed: dict[str, str] = {}
        if wanted["kind"]:
            narrowed["kind"] = wanted["kind"]
        if wanted["since"]:
            narrowed["since"] = wanted["since"].isoformat()
        if wanted["until"]:
            narrowed["until"] = wanted["until"].isoformat()
        partner = wanted["partner"].commercial_partner_id
        if partner:
            key = "vat_id" if partner.vat else "party"
            narrowed[key] = partner.vat or partner.name
        return narrowed

    @api.model
    def _ask(
        self,
        connection,
        query: str,
        wanted: Wanted,
        shown: int,
        read: bool = False,
        off: Collection[str] = (),
        more: Json | None = None,
        own: Sequence[Part] = (),
    ) -> Json:
        """Pages through what one business has until enough may be shown:
        `results`, and of the question what Ocost understood (`parts`), which of
        it hides everything (`without`) and the fairs it asks for (`events`)."""
        client, until = connection._client(), time.monotonic() + BUDGET
        narrowed: Json = {**self._narrowed(wanted), **(more or {})}
        if any(p["field"] in BOOKS for p in own):
            narrowed.setdefault("kind", BILLED)
        # Of what Ocost read its answer is the one its own Files gives. Then the
        # older files it only made searchable, without a date or a party of their
        # own: the record in Odoo decides. So it does whose a document is, when
        # the person chose a partner.
        found: dict[str, Result] = {}
        parts: list[Part] = []
        without: list[str] = []
        events: list[Json] = []
        files: dict[str, str] = {}  # of the documents
        asks: list[Part] = [*own]
        sentence = {"read": "true", "off": sorted(off)} if read and query else {}
        for first in (True, False):
            if not first and not (query and (narrowed or parts)):
                break
            params = {**narrowed, **sentence} if first else {}
            if query:
                params["q"] = query if first else self._left_to_find(query, parts)
            for at, page in enumerate(self._pages(client, params, until)):
                if first and not at:
                    parts = page.get("understood") or []
                    said = {*off, *(p.get("field") for p in parts)}
                    asks = [*parts, *own]
                    named = {p.get("field") for p in parts}
                    without = [w["field"] for w in page.get("without") or []]
                    without = [field for field in without if field in named]
                    events = page.get("events") or []
                    found |= self._of_sum(connection, client, query, params, said)
                hits = page.get("results", [])
                files |= {
                    h["document_id"]: h["file_id"] for h in hits if h.get("document_id")
                }
                allowed = self._allowed(connection, hits)
                for hit in hits:
                    places = allowed.get(hit.get("file_id"), [])
                    if hit.get("file_id") in found or not places:
                        continue
                    if not first and hit.get("document_id") and not wanted["partner"]:
                        continue
                    result = self._result(hit, places)
                    if self._fits(result, places, None if first else wanted, asks):
                        found[hit["file_id"]] = result
                if len(found) >= shown:
                    break
            if len(found) >= shown or time.monotonic() > until:
                break
        return {
            "results": list(found.values())[:shown],
            "parts": parts,
            "without": without,
            "events": self._events(connection, events, files, found),
        }

    @api.model
    def _events(
        self, connection, events: list[Json], files: dict[str, str], found: Collection
    ) -> list[Json]:
        """The fairs asked for, each with what probably belongs to it. Its name
        is read from its own documents: who may open none isn't told of it."""
        told = []
        allowed = self._allowed(connection, [h for e in events for h in e["belongs"]])
        for event in events:
            if not any(files.get(d) in found for d in event["documents"]):
                continue
            days = [format_date(self.env, event[end]) for end in ("since", "until")]
            place = event.get("place")
            belongs = {
                hit["file_id"]: self._result(hit, allowed[hit["file_id"]])
                for hit in event["belongs"]
                if hit["file_id"] in allowed and hit["file_id"] not in found
            }
            about = [
                place if event.get("name") else "",
                " – ".join(dict.fromkeys(days)),
            ]
            told.append(
                {
                    "name": event.get("name") or self.env._("Fair in %s", place or "…"),
                    "about": " · ".join(x for x in about if x),
                    "project": event.get("project"),
                    "belongs": list(belongs.values()),
                }
            )
        return told

    @api.model
    def _pages(self, client, params: Json, until: float) -> Iterator[Json]:
        """What Ocost finds, page by page, while a person still waits."""
        for offset in range(0, DEEPEST + 1, PAGE):
            page = client.search({**params, "limit": PAGE, "offset": offset})
            yield page
            if len(page.get("results", [])) < PAGE or time.monotonic() > until:
                return

    @api.model
    def _left_to_find(self, query: str, parts: list[Part]) -> str:
        """What is left to look for once the rest of a sentence is a filter:
        "Messe" of "Messe Rechnungen"."""
        said = [str(v) for p in parts if p.get("field") == "words" for v in p["values"]]
        return " ".join(said) or query

    @api.model
    def _fits(
        self,
        result: Result,
        places: list[tuple],
        wanted: Wanted | None,
        parts: list[Part],
    ) -> bool:
        """Whether a hit is what was asked for. What Ocost filtered itself (no
        `wanted`) falls away only where the books say otherwise: that a bill is
        paid it has as open, or the other way round, and how it was paid."""
        if wanted:
            return self._fits_wanted(result, places, wanted) and self._fits_parts(
                result, places, parts
            )
        asked = [p for p in parts if p.get("field") in BOOKS]
        if asked and not any(
            all(self._fits_part(p, result, record) for p in asked)
            for _file, record in places
        ):
            return False
        asked = [p for p in parts if p.get("field") == "status"]
        # sudo: compared, never shown.
        bills = [
            record
            for _file, record in places
            if (record.sudo()._ocost_record().get("facts") or {}).get("paid")
        ]
        return not (asked and bills) or any(
            all(self._fits_part(p, {}, record) for p in asked) for record in bills
        )

    @api.model
    def _of_sum(
        self, connection, client, query: str, params: Json, said: set
    ) -> dict[str, Result]:
        """The documents of exactly the sum named beside other words
        ("Hetzner 166,49"), listed first: Ocost looks for it as a word, which
        "€166.49" doesn't hold. A sum alone it finds itself, and one the
        sentence `said` something of ("over 100.00") is no such sum."""
        named = SUM.search(query)
        rest = SUM.sub(" ", query, count=1).strip()
        if not named or len(rest) < 2 or "gross" in said:
            return {}
        gross = f"{re.sub(r'[^0-9]', '', named[1])}.{named[2]}"
        asked = {**params, "gross_min": gross, "gross_max": gross}
        try:
            page = client.search({**asked, "q": rest, "limit": PAGE, "offset": 0})
        except OcostError as e:
            _logger.info("Ocost: a sum wasn't looked for (%s)", e.kind)
            return {}
        hits = page.get("results", [])
        allowed = self._allowed(connection, hits)
        # The rest was found too, and the sum to the cent: none fits better.
        whole = {"score": 1, "why": "amount"} if hits and "score" in hits[0] else {}
        return {
            hit["file_id"]: self._result({**hit, **whole}, allowed[hit["file_id"]])
            for hit in hits
            if allowed.get(hit.get("file_id"))
        }

    @api.model
    def _fits_parts(
        self, result: Result, places: list[tuple], parts: Sequence[Part]
    ) -> bool:
        """Whether the record in Odoo is what a sentence asked for: the bill's
        own currency, amount and dates decide of a file Ocost only made
        searchable. What Odoo doesn't know is no."""
        return not parts or any(
            all(self._fits_part(part, result, record) for part in parts)
            for _file, record in places
        )

    @api.model
    def _fits_part(self, part: Part, result: Result, record) -> bool:
        # sudo: compared, never shown.
        record = record.sudo()
        facts = record._ocost_record().get("facts") or {}
        field, values = part.get("field"), part.get("values") or []
        if field == "words":
            return True  # it was searched for by them
        has: Any = None
        fits = False
        if field == "kind":
            has = result["kind"]
            fits = has in values
        elif field == "party":
            partner = record._ocost_partner()
            has = {
                (name or "").casefold()
                for name in (partner.name, partner.commercial_partner_id.name)
            } - {""}
            fits = bool(has & {str(v).casefold() for v in values})
        elif field == "currency":
            has = facts.get("currency")
            fits = has in values
        elif field in ("issued", "due"):
            has = facts.get("due_date") if field == "due" else result["date"]
            since, until = self._span(part)
            fits = bool(has) and (since or has) <= has <= (until or has)
        elif field == "gross":
            has = self._gross(part, facts, record)
            fits = has is not None and self._between(part, has)
        elif field == "direction":
            sides = {"in": "incoming", "out": "outgoing"}
            has = record._name == "account.move" and sides.get(
                record.move_type.partition("_")[0]
            )
            fits = has in values
        elif field == "status":
            has = facts.get("paid") and ("paid" if facts["paid"] == "yes" else "open")
            fits = has in values
        elif field == "country":
            has = record._ocost_partner().commercial_partner_id.country_id.code
            fits = has in values
        elif field in ("format", "origin", *BOOKS):
            has = self._of_file(field, result, record)
            fits = bool(has & {*values})
        return bool(has) and fits != bool(part.get("excluded"))

    @api.model
    def _of_file(self, field: str, result: Result, record) -> set[str]:
        """What a file Ocost only made searchable is, and how its bill was paid."""
        if field == "origin":
            return {"api"}  # Ocost has it from here
        if field == "format":
            kinds = (f for f, types in FORMATS if re.match(types, result["mimetype"]))
            return {next(kinds, "other")}
        if record._name != "account.move":
            return set()
        journals, banks = self._paid_from(record)
        if field == "bank":
            return {"with" if banks else "without"}
        return {str(i) for i in journals.ids}

    @api.model
    def _paid_from(self, bill) -> tuple[Any, bool]:
        """The journals a bill was paid from, by a payment or a booking matched
        with it, and whether a bank's booking is among them."""
        entries = bill._get_reconciled_amls().move_id
        payments = entries.origin_payment_id | bill.matched_payment_ids.filtered(
            lambda p: p.state in ("in_process", "paid")
        )
        booked = entries.statement_line_id.journal_id
        seen = booked | payments.filtered("is_matched").journal_id
        banks = seen.filtered(lambda j: j.type in ("bank", "credit"))
        return booked | payments.journal_id, bool(banks)

    @api.model
    def _gross(self, part: Part, facts: Json, record) -> float | None:
        """The bill's total in the currency the sentence's amount is in; that is
        the company's own unless it says."""
        if facts.get("gross") is None:
            return None
        if part.get("currency") in (None, facts["currency"]):
            own = record.company_id.currency_id.name
            if part.get("currency") or facts["currency"] == own:
                return float(facts["gross"])
            return abs(record.amount_total_signed)
        return None

    @api.model
    def _between(self, part: Part, gross: float) -> bool:
        low, high = part.get("gross_min"), part.get("gross_max")
        over = (
            low is None
            or gross > float(low)
            or (gross == float(low) and not part.get("above"))
        )
        under = (
            high is None
            or gross < float(high)
            or (gross == float(high) and not part.get("below"))
        )
        return over and under

    # What was understood, as the page shows it

    @api.model
    def _told(self, parts: list[Part]) -> Json:
        """What Ocost understood: `filled`, what the page has a field for, and
        `chips`, a word for each of the others."""
        filled: Json = {}
        chips: list[Json] = []
        own = next(
            (
                p["values"][0]
                for p in parts
                if p.get("field") == "currency"
                and len(p.get("values") or []) == 1
                and not p.get("excluded")
            ),
            None,
        )
        for part in parts:
            field, values = part.get("field"), part.get("values") or []
            if not part.get("excluded"):
                if field == "kind" and ("invoice" in values or len(values) == 1):
                    kind = "invoice" if "invoice" in values else values[0]
                    if kind in self._kinds():
                        filled["kind"] = kind
                        continue
                if field == "issued":
                    filled |= {k: part.get(k) for k in ("since", "until")}
                    continue
                if field == "party" and len(values) == 1:
                    found = self.env["res.partner"].search(
                        [("name", "=ilike", values[0])], limit=2
                    )
                    if len(found) == 1:
                        filled |= {"partnerId": found.id, "partnerName": found.name}
                        continue
            if text := self._word(part, own):
                keys = {"keys": part["keys"]} if part.get("keys") else {}
                chips.append({"field": field, "text": text, **keys})
        return {"filled": filled, "chips": chips}

    @api.model
    def _span(self, part: Part) -> tuple[str | None, str | None]:
        """The days a part is about, a sentence's or a filter's."""
        for ends in (("since", "until"), ("due_since", "due_until")):
            if any(part.get(k) for k in ends):
                return part.get(ends[0]), part.get(ends[1])
        return part.get("ends_since"), part.get("ends_until")

    @api.model
    def _word(self, part: Part, currency: str | None) -> str:
        field, values = part.get("field"), [str(v) for v in part.get("values") or []]
        if field == "gross":
            return self._money(part, part.get("currency") or currency)
        if field in ("issued", "due", "ends"):
            days = [format_date(self.env, d) if d else "…" for d in self._span(part)]
            span = days[0] if days[0] == days[1] else " – ".join(days)
            if field == "ends":
                return self.env._("Contract ends %s", span)
            return self.env._("Due %s", span) if field == "due" else span
        if field == "discount":
            return self.env._("Discount to take")
        if field == "country":
            found = self.env["res.country"].search([("code", "in", values)])
            return ", ".join(c.name or "" for c in found) or ", ".join(values)
        if field == "account":
            return f"•••• {values[0]}"
        if field == "words":
            return self.env._("Holds “%s”", " ".join(values))
        if field in BY_ID:
            return values[0]  # its name is among the page's choices
        choices = {"kind": self._kinds(), **self._choices()}
        if field not in ("party", "currency", *choices):
            return ""
        names = choices.get(field, {})
        said = ", ".join(
            values if field == "party" else [names.get(v, v) for v in values]
        )
        return self.env._("All but %s", said) if part.get("excluded") else said

    @api.model
    def _money(self, part: Part, code: str | None) -> str:
        Currency = self.env["res.currency"].with_context(active_test=False)
        currency = Currency.search([("name", "=", code)], limit=1) if code else Currency
        currency = currency or self.env.company.currency_id
        low, high = (
            format_amount(self.env, float(part[k]), currency)
            if part.get(k) is not None
            else ""
            for k in ("gross_min", "gross_max")
        )
        if low and high:
            return f"{low} – {high}"
        if low:
            over, least = self.env._("Over %s", low), self.env._("From %s", low)
            return over if part.get("above") else least
        under, most = self.env._("Under %s", high), self.env._("Up to %s", high)
        return under if part.get("below") else most

    @api.model
    def _allowed(self, connection, hits: list[Json]) -> dict[str, list]:
        """{file: [(attachment, record)]} this person may read, by Odoo's own
        checks on the file and on its record. What can't be checked, or isn't
        known here, isn't shown."""
        hits = [h for h in hits if h.get("file_id")]
        ids = [h["file_id"] for h in hits]
        hashes = [h["content_hash"] for h in hits if h.get("content_hash")]
        # sudo: which file is which attachment. Nothing of it is shown before
        # the person's own rights are checked below.
        rows = (
            self.env["ocost.file"]
            .sudo()
            .search(
                [
                    ("connection_id", "=", connection.id),
                    ("withdrawn", "=", False),
                    ("attachment", "!=", False),
                    "|",
                    ("ocost_id", "in", ids),
                    ("sha256", "in", hashes),
                ]
            )
        )
        readable = self._readable([row.attachment for row in rows])
        allowed = {}
        for hit in hits:
            for row in rows:
                same = row.ocost_id == hit["file_id"] or (
                    row.sha256 and row.sha256 == hit.get("content_hash")
                )
                if same and row.attachment in readable:
                    allowed.setdefault(hit["file_id"], []).append(
                        readable[row.attachment]
                    )
        return allowed

    @api.model
    def _readable(self, attachment_ids: list[int]) -> dict[int, tuple]:
        """{id: (attachment, record)} of those the person may read."""
        env = self.env(su=False)
        enabled = self.env["ocost.scope"]._enabled()
        by_model, readable = {}, {}
        attachments = env["ir.attachment"].browse(attachment_ids).exists()
        # Not `_filtered_access`: Odoo 18 doesn't ask the file's record there.
        for attachment in attachments._filter_attachment_access(attachments.ids):
            if attachment.res_model in enabled and not attachment.res_field:
                by_model.setdefault(attachment.res_model, []).append(attachment)
        for model, files in by_model.items():
            try:
                records = env[model].browse([f.res_id for f in files]).exists()
                records = {r.id: r for r in records._filtered_access("read")}
                for file in files:
                    if file.res_id in records:
                        readable[file.id] = (file, records[file.res_id])
            except Exception:  # noqa: BLE001  (a check that fails is a no)
                _logger.warning("Ocost: rights on %s couldn't be checked", model)
        return readable

    @api.model
    def _result(self, hit: Json, places: list[tuple]) -> Result:
        attachment, record = places[0]
        # sudo: what kind of record it is, and whose; the partner's name is
        # shown only to those who may read the partner.
        on_record = record.sudo()._ocost_record()
        kind = hit.get("kind") or KIND_OF_RECORD.get(on_record["kind"], "other")
        partner = record.sudo()._ocost_partner().sudo(False)
        # The day Ocost read, else the bill's in Odoo. The day the file was added
        # is said as that, and never decides whether it is of a period.
        its_own = (on_record.get("facts") or {}).get("date")
        day = fields.Date.to_date(hit.get("issue_date") or its_own)
        added = format_date(self.env, attachment.create_date.date())
        amount = None
        if hit.get("gross") is not None and hit.get("currency"):
            currency = (
                self.env["res.currency"]
                .with_context(active_test=False)
                .search([("name", "=", hit["currency"])], limit=1)
            )
            if currency:
                amount = format_amount(self.env, hit["gross"], currency)
        passages = [
            {"page": p.get("page"), "parts": self._parts(p)}
            for p in hit.get("passages") or []
        ]
        who = partner.name if partner and partner.has_access("read") else None
        title = who or self._other_side(hit) or attachment.name
        kind_name = self._kinds().get(kind) or self._kinds()["other"]
        # Copies of one file have one name: it is said once.
        named: dict[str, Json] = {}
        for _file, r in places:
            if r._name != OWN:
                archived = "active" in r._fields and not r.active
                record = {"model": r._name, "id": r.id, "name": r.display_name}
                named.setdefault(r.display_name, {**record, "archived": archived})
        records = list(named.values())[:5]
        first = records[0] if records else {"name": "", "archived": False}
        place = "" if first["name"] in (title, attachment.name) else first["name"]
        if place and first["archived"]:
            place = self.env._("%s (archived)", place)
        what = " ".join(x for x in (kind_name, hit.get("number")) if x)
        on = format_date(self.env, day) if day else self.env._("added %s", added)
        where = [place, attachment.name if attachment.name != title else ""]
        why = hit.get("why")
        found = "holds" if why in HOLDS else "fits"
        return {
            "id": attachment.id,
            "name": attachment.name,
            "mimetype": attachment.mimetype,
            "kind": kind,
            "title": title,
            "amount": amount,
            # In one line, and beside a column that has the day.
            "line": " · ".join(x for x in (what, on, *where) if x),
            "about": " · ".join(x for x in (what, hit.get("account"), *where) if x),
            "on": on,
            "date": day.isoformat() if day else None,
            "passages": passages,
            "records": records,
            # How good a match it is, from 0 to 1, and what makes it one.
            "score": hit.get("score"),
            "why": self._whys().get(why, ""),
            "group": "similar" if why == "meaning" else found,
        }

    @api.model
    def _whys(self) -> dict[str, str]:
        return {
            "number": self.env._("Its number"),
            "amount": self.env._("Its amount"),
            "sender": self.env._("Who it is from"),
            "name": self.env._("Its name"),
            "text": self.env._("Says it as typed"),
            "fact": self.env._("Read from it"),
            "part": self.env._("In a longer word"),
            "form": self.env._("Says it in another form"),
            "category": self.env._("What it bills is of this kind"),
            "meaning": self.env._("Means the same"),
        }

    @api.model
    def _other_side(self, hit: Json) -> str | None:
        """Whom a document is from; one of the company's own, whom it is to."""
        seller, buyer = hit.get("seller"), hit.get("buyer")
        own = self.env.company.name.casefold()
        if buyer and own in (seller or "").casefold() and own not in buyer.casefold():
            return self.env._("To %s", buyer)
        return seller

    @api.model
    def _parts(self, passage: Json) -> list[list]:
        """The passage cut at its marks: [[words, marked]]. Here, since Ocost
        counts characters as Python does and a browser doesn't."""
        text, at, parts = passage.get("text") or "", 0, []
        for start, end in sorted(passage.get("highlights") or []):
            if start < at or end > len(text):
                continue
            parts += [[text[at:start], False], [text[start:end], True]]
            at = end
        parts.append([text[at:], False])
        return [[LEADERS.sub(" … ", bit), on] for bit, on in parts if bit]

    @api.model
    def _fits_wanted(self, result: Result, places: list[tuple], wanted: Wanted) -> bool:
        if wanted["kind"] and result["kind"] != wanted["kind"]:
            return False
        if wanted["since"] or wanted["until"]:
            day = fields.Date.to_date(result["date"])
            if not day or not (wanted["since"] or day) <= day:
                return False
            if day > (wanted["until"] or day):
                return False
        partner = wanted["partner"].commercial_partner_id
        return not partner or any(
            # sudo: compared, never shown.
            r.sudo()._ocost_partner().commercial_partner_id == partner
            for _file, r in places
        )

    # Without Ocost: Odoo's own knowledge

    @api.model
    def _plain(
        self, attachments, wanted: Wanted, shown: int, own: Sequence[Part] = ()
    ) -> list[Result]:
        readable = self._readable(attachments.ids)
        results = []
        for attachment in attachments:
            if attachment.id in readable:
                places = [readable[attachment.id]]
                result = self._result({}, places)
                if self._fits_wanted(result, places, wanted) and self._fits_parts(
                    result, places, own
                ):
                    results.append(result)
        return results[:shown]

    @api.model
    def _by_name(
        self, query: str, wanted: Wanted, shown: int, own: Sequence[Part] = ()
    ) -> list[Result]:
        Attachment = self.env["ir.attachment"]
        found = Attachment.search(
            AND([Attachment._ocost_domain(), [("name", "ilike", query)]]),
            limit=shown * 5,
            order="id desc",
        )
        return self._plain(found, wanted, shown, own)

    @api.model
    def _latest(
        self, wanted: Wanted, shown: int, own: Sequence[Part] = ()
    ) -> list[Result]:
        """A partner's newest files, before anything is asked."""
        if not wanted["partner"]:
            return []
        Attachment = self.env["ir.attachment"]
        partner = wanted["partner"].commercial_partner_id
        places = [FALSE_DOMAIN]
        for model in self.env["ocost.scope"]._enabled():
            Model = self.env[model]
            field = "id" if model == "res.partner" else "partner_id"
            if field not in Model._fields or not Model.has_access("read"):
                continue
            if field == "partner_id" and (
                Model._fields[field].comodel_name != "res.partner"
                or not Model._fields[field]._description_searchable
            ):
                continue
            ids = Model.with_context(active_test=False).search(
                [(field, "child_of", partner.id)], limit=1000, order="id desc"
            )
            places.append([("res_model", "=", model), ("res_id", "in", ids.ids)])
        found = Attachment.search(
            AND([Attachment._ocost_domain(), OR(places)]),
            limit=shown * 5,
            order="id desc",
        )
        return self._plain(found, wanted, shown, own)

    @api.model
    @api.readonly
    def search_records(self, query: str) -> list[Json]:
        """Records by their name, as Odoo finds them: beside the documents in
        the command palette."""
        self._only_employees()
        found = []
        for model in BY_NAME:
            if (query or "").strip() and model in self.env:
                Model = self.env[model]
                if Model.has_access("read"):
                    label = self.env["ir.model"]._get(model).name
                    found += [
                        {"model": model, "id": i, "name": name, "label": label}
                        for i, name in Model.name_search(query.strip(), limit=3)
                    ]
        return found

    # "In sync", for administrators

    def _over_plan_words(self) -> str | bool:
        """What waits for the plan's next month, and until which day."""
        rows = self.env["ocost.file"]
        count = self and rows.search_count(
            [("connection_id", "=", self.id), ("over_plan", "=", True)]
        )
        if not count:
            return False
        if not self.plan_renews:
            return self.env._("Your plan is used up. Documents that wait: %s.", count)
        return self.env._(
            "Your plan is used up. Documents that wait: %(count)s. "
            "Ocost reads them by itself from %(day)s.",
            count=count,
            day=format_date(self.env, self.plan_renews),
        )

    @api.model
    @api.readonly
    def sync_status(self) -> Json:
        connection = self.search([("company_id", "=", self.env.company.id)])
        rows = self.env["ocost.file"].search(
            [("connection_id", "=", connection.id)], limit=30
        )
        states = rows._statuses()
        left, minutes = connection._pace() if connection else (0, None)
        return {
            "id": connection.id,
            "state": connection.state or "new",
            "state_name": dict(
                self._fields["state"]._description_selection(self.env)
            ).get(connection.state or "new"),
            "problem": connection.problem,
            "business": connection.business_name,
            "looked": connection.looked_at
            and (fields.Datetime.now() - connection.looked_at).total_seconds(),
            "total": connection.files_total,
            "there": connection.files_there,
            "waiting": connection.files_waiting,
            "left": left,
            "minutes": minutes,
            "importing": connection.state == "on" and not connection.import_done,
            "paused": connection.import_paused,
            "deletions": len(connection._waiting()),
            "over_plan": connection._over_plan_words(),
            "look": [
                {"id": r.id, "name": r.name, "where": r.record_name}
                for r in rows.search(
                    [
                        ("connection_id", "=", connection.id),
                        ("confidential", "=", "told"),
                    ],
                    limit=20,
                )
            ],
            "rows": [
                {
                    "id": r.id,
                    "name": r.name,
                    "in": r.direction == "in",
                    "state": r.state,
                    "state_name": states[r.state],
                    "reason": r.reason,
                    "where": r.res_model != OWN and r.record_name,
                    "folder": r.aside
                    and not r.expense_note
                    and r.folder_id.complete_name,
                }
                for r in rows
            ],
        }

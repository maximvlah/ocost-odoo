import logging
import re
import time
from collections.abc import Sequence
from datetime import date
from typing import Any

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.fields import Domain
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
Wanted = dict[str, Any]  # kind, partner, since and until, or none of them
Result = dict[str, Any]  # one document as the page shows it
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
    def _only_employees(self):
        if not self.env.user._is_internal():
            raise AccessError(self.env._("Only employees search here."))

    @api.model
    @api.readonly
    def search_info(self) -> Json:
        """What the search page needs before the first question."""
        self._only_employees()
        return {
            "connected": bool(self._mine()),
            "admin": self.env.user.has_group("base.group_system"),
            "kinds": list(self._kinds().items()),
        }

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
    ):
        """Documents by what they say, only those this person may open in
        Odoo. How many fell away is never said. With `read` the question is
        read as a sentence, what it asks for told back (`_told`); `off`:
        what of that was taken off."""
        self._only_employees()
        query = (query or "").strip()[:200]
        shown = min(max(int(shown), 1), SHOWN)
        wanted = {
            "kind": kind or None,
            "partner": self.env["res.partner"]
            .browse(int(partner_id) if partner_id else ())
            .exists(),
            "since": fields.Date.to_date(since) or None,
            "until": fields.Date.to_date(until) or None,
        }
        wanted["partner"].check_access("read")
        if not query:
            return {"results": self._latest(wanted, shown), "offline": False}
        results: list[list[Result]] = []
        asked: list[Part] = []
        reached = False
        for connection in self._mine():
            try:
                hits, parts = self._ask(connection, query, wanted, shown, read, off)
                results.append(hits)
                asked, reached = asked or parts, True
            except OcostError as e:
                _logger.info("Ocost: a search wasn't answered (%s)", e.kind)
        if not reached:
            return {"results": self._by_name(query, wanted, shown), "offline": True}
        # Several companies: each one's best, in turn.
        merged = [
            hits[i]
            for i in range(max(map(len, results)))
            for hits in results
            if i < len(hits)
        ]
        told = self._told(asked) if asked else {}
        return {"results": merged[:shown], "offline": False, **told}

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
        off: Sequence[str] = (),
    ) -> tuple[list[Result], list[Part]]:
        """Pages through what one business has until enough may be shown, and
        what Ocost understood of the question."""
        client, until = connection._client(), time.monotonic() + BUDGET
        narrowed = self._narrowed(wanted)
        # What Ocost read decides first; then everything it finds, decided by
        # the record in Odoo: older files are only searchable, without a date
        # or a party of their own.
        found: dict[str, Result] = {}
        parts: list[Part] = []
        sentence = {"read": "true", "off": list(off)} if read else {}
        for first in (True, False):
            if not first and not narrowed and not parts:
                break
            params = {**narrowed, **sentence} if first else {}
            for offset in range(0, DEEPEST + 1, PAGE):
                asked = {**params, "q": query, "limit": PAGE, "offset": offset}
                try:
                    page = client.search(asked)
                except OcostError as e:
                    # An Ocost from before it read sentences knows no `read`.
                    if e.kind != "refused" or not sentence or not first or offset:
                        raise
                    params, sentence = narrowed, {}
                    page = client.search(
                        {**params, "q": query, "limit": PAGE, "offset": offset}
                    )
                if first and not offset:
                    parts = page.get("understood") or []
                    said = {*off, *(p.get("field") for p in parts)}
                    found |= self._of_sum(connection, client, query, params, said)
                hits = page.get("results", [])
                allowed = self._allowed(connection, hits)
                for hit in hits:
                    places = allowed.get(hit.get("file_id"), [])
                    if hit.get("file_id") in found or not places:
                        continue
                    result = self._result(hit, places)
                    if first or (
                        self._fits_wanted(result, places, wanted)
                        and self._fits_parts(result, places, parts)
                    ):
                        found[hit["file_id"]] = result
                if len(hits) < PAGE or len(found) >= shown:
                    break
                if time.monotonic() > until:
                    return list(found.values())[:shown], parts
            if len(found) >= shown or time.monotonic() > until:
                break
        return list(found.values())[:shown], parts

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
        return {
            hit["file_id"]: self._result(hit, allowed[hit["file_id"]])
            for hit in hits
            if allowed.get(hit.get("file_id"))
        }

    @api.model
    def _fits_parts(
        self, result: Result, places: list[tuple], parts: list[Part]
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
            since, until = part.get("since"), part.get("until")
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
        return bool(has) and fits != bool(part.get("excluded"))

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
                chips.append({"field": field, "text": text})
        return {"filled": filled, "chips": chips}

    @api.model
    def _word(self, part: Part, currency: str | None) -> str:
        field, values = part.get("field"), [str(v) for v in part.get("values") or []]
        if field == "gross":
            return self._money(part, part.get("currency") or currency)
        if field in ("issued", "due"):
            days = [
                format_date(self.env, part[k]) if part.get(k) else "…"
                for k in ("since", "until")
            ]
            span = days[0] if days[0] == days[1] else " – ".join(days)
            return self.env._("Due %s", span) if field == "due" else span
        if field == "words":
            return self.env._("Holds “%s”", " ".join(values))
        names = {
            **self._kinds(),
            "incoming": self.env._("From suppliers"),
            "outgoing": self.env._("To customers"),
            "open": self.env._("Not paid"),
            "paid": self.env._("Paid"),
        }
        if field not in ("kind", "party", "currency", "direction", "status"):
            return ""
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
        for attachment in attachments._filtered_access("read"):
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
        day = fields.Date.to_date(hit.get("issue_date"))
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
        said = [
            " ".join(x for x in (kind_name, hit.get("number")) if x),
            format_date(self.env, day or attachment.create_date.date()),
            place,
            attachment.name if attachment.name != title else "",
        ]
        return {
            "id": attachment.id,
            "name": attachment.name,
            "mimetype": attachment.mimetype,
            "kind": kind,
            "title": title,
            "amount": amount,
            "line": " · ".join(x for x in said if x),
            "date": (day or attachment.create_date.date()).isoformat(),
            "passages": passages,
            # Ocost also calls a passage found by its meaning that has them.
            "words": not passages
            or any(on for p in passages for _bit, on in p["parts"]),
            "records": records,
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
        day = date.fromisoformat(result["date"])
        if wanted["since"] and day < wanted["since"]:
            return False
        if wanted["until"] and day > wanted["until"]:
            return False
        partner = wanted["partner"].commercial_partner_id
        return not partner or any(
            # sudo: compared, never shown.
            r.sudo()._ocost_partner().commercial_partner_id == partner
            for _file, r in places
        )

    # Without Ocost: Odoo's own knowledge

    @api.model
    def _plain(self, attachments, wanted: Wanted, shown: int) -> list[Result]:
        readable = self._readable(attachments.ids)
        results = []
        for attachment in attachments:
            if attachment.id in readable:
                places = [readable[attachment.id]]
                result = self._result({}, places)
                if self._fits_wanted(result, places, wanted):
                    results.append(result)
        return results[:shown]

    @api.model
    def _by_name(self, query: str, wanted: Wanted, shown: int) -> list[Result]:
        Attachment = self.env["ir.attachment"]
        found = Attachment.search(
            Domain(Attachment._ocost_domain()) & Domain("name", "ilike", query),
            limit=shown * 5,
            order="id desc",
        )
        return self._plain(found, wanted, shown)

    @api.model
    def _latest(self, wanted: Wanted, shown: int) -> list[Result]:
        """A partner's newest files, before anything is asked."""
        if not wanted["partner"]:
            return []
        Attachment = self.env["ir.attachment"]
        partner = wanted["partner"].commercial_partner_id
        places = Domain.FALSE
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
            places |= Domain("res_model", "=", model) & Domain("res_id", "in", ids.ids)
        found = Attachment.search(
            Domain(Attachment._ocost_domain()) & places,
            limit=shown * 5,
            order="id desc",
        )
        return self._plain(found, wanted, shown)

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

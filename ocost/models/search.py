import logging
import time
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
Wanted = dict[str, Any]  # kind, partner, since and until, or none of them
Result = dict[str, Any]  # one document as the page shows it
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
        self, query, kind=None, partner_id=None, since=None, until=None, shown=SHOWN
    ):
        """Documents by what they say, only those this person may open in
        Odoo. How many fell away is never said."""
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
        reached = False
        for connection in self._mine():
            try:
                results.append(self._ask(connection, query, wanted, shown))
                reached = True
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
        return {"results": merged[:shown], "offline": False}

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
    def _ask(self, connection, query: str, wanted: Wanted, shown: int) -> list[Result]:
        """Pages through what one business has until enough may be shown."""
        client, until = connection._client(), time.monotonic() + BUDGET
        narrowed = self._narrowed(wanted)
        # What Ocost read decides first; then everything it finds, decided by
        # the record in Odoo: older files are only searchable, without a date
        # or a party of their own.
        found: dict[str, Result] = {}
        for params in [narrowed, {}] if narrowed else [{}]:
            for offset in range(0, DEEPEST + 1, PAGE):
                page = client.search(
                    {**params, "q": query, "limit": PAGE, "offset": offset}
                )
                hits = page.get("results", [])
                allowed = self._allowed(connection, hits)
                for hit in hits:
                    places = allowed.get(hit.get("file_id"), [])
                    if hit.get("file_id") in found or not places:
                        continue
                    result = self._result(hit, places)
                    if params or self._fits_wanted(result, places, wanted):
                        found[hit["file_id"]] = result
                if len(hits) < PAGE or len(found) >= shown:
                    break
                if time.monotonic() > until:
                    return list(found.values())
            if len(found) >= shown or time.monotonic() > until:
                break
        return list(found.values())[:shown]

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
            {
                "page": p.get("page"),
                "parts": self._parts(p),
                "meaning": p.get("found_by") == "meaning",
            }
            for p in hit.get("passages") or []
        ]
        who = partner.name if partner and partner.has_access("read") else None
        return {
            "id": attachment.id,
            "name": attachment.name,
            "mimetype": attachment.mimetype,
            "kind": kind,
            "kind_name": self._kinds().get(kind) or self._kinds()["other"],
            "line": " · ".join(
                x
                for x in (
                    who or hit.get("seller"),
                    format_date(self.env, day or attachment.create_date.date()),
                    amount,
                )
                if x
            ),
            "date": (day or attachment.create_date.date()).isoformat(),
            "passages": passages,
            "words": any(not p["meaning"] for p in passages) or not passages,
            "records": [
                {
                    "model": r._name,
                    "id": r.id,
                    "name": r.display_name,
                    "archived": "active" in r._fields and not r.active,
                }
                for _file, r in places[:5]
                if r._name != OWN
            ],
        }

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
        return [p for p in parts if p[0]]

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

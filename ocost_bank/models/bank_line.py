import logging
import re
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import timedelta
from typing import Literal

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.osv.expression import OR
from odoo.tools import format_amount, format_date

from odoo.addons.base.models.res_bank import sanitize_account_number
from odoo.addons.ocost.client import Client, Json, OcostError
from odoo.addons.ocost.models.search import BUDGET, PAGE
from odoo.addons.ocost_account.models.file import BILLS

from .told import ASKED

_logger = logging.getLogger(__name__)

# These, and what a payment cites, are Ocost's own rules (its `matching.py`).
BEFORE, AFTER = timedelta(days=120), timedelta(days=7)
AROUND = timedelta(days=10)  # Less than half of what is paid every month.
SHOWN = 8
FITS = ("off", "fits", "exact")
Ids = Sequence[int] | int
# In too many companies' names to tell one from another.
COMMON = {"gmbh", "mbh", "ohg", "inc", "llc", "ltd", "limited", "sas", "sarl"}
COMMON |= {"und", "and", "the", "company", "group", "gruppe", "holding", "online"}
COMMON |= {"deutschland", "deutsche", "germany", "ireland", "europe", "international"}
COMMON |= {"service", "services"}


DATES = re.compile(
    r"\b(?:\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2})|\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{1,2}\.\d{1,2}\.)(?!\d)"
)
# A number after its label ("Rechnung Nr. 4711"); a year or a month is none.
CITED = re.compile(
    r"\b(?:invoice|inv|rechnung|rechnungsnummer|rechnungsnr|rg|re|rnr|faktura"
    r"|factura|facture|fattura)\b\.?(?:\s*(?:(?:nr|no|nummer|number)\b\.?|#))?"
    r"[\s:#.-]*([0-9a-z][0-9a-z/-]*)",
    re.IGNORECASE,
)
PERIOD = re.compile(r"(?:\d{1,2}[/.-])?(?:19|20)\d\d")
# Who takes the money itself takes it into any account of its own.
DEBIT = re.compile(
    r"lastschrift|direct.?debit|mandat|kartenzahlung|card", re.IGNORECASE
)


def _plain(text: str | None) -> str:
    return re.sub(r"[\W_]+", "", text or "").casefold()


def _numbered(number: str) -> bool:
    """One that can be told in a payment's text, no bare 3 and no word."""
    return len(number) >= 4 and any(c.isdigit() for c in number)


def _keys(text: str | None) -> set[str]:
    """A text's words, and up to four of them as one: "RE 2026 0042"."""
    words = re.findall(r"[^\W_]+", DATES.sub(" ", text or "").casefold())
    some = range(len(words))
    return {"".join(words[i:j]) for i in some for j in range(i + 1, i + 5)}


class AccountBankStatementLine(models.Model):
    """The document a payment was for, while nothing is booked for it: Ocost
    has it, and a person says that it is the one."""

    _inherit = "account.bank.statement.line"

    @api.readonly
    def ocost_documents(self) -> dict[int, Json]:
        """What these payments were for, as far as this person may open it in
        Odoo. A payment that isn't in the answer wasn't looked for."""
        Connection = self.env["ocost.connection"]
        told = {}
        for line, (said, sure, found) in self._ocost_found().items():
            documents = []
            for hit, places, move in found:
                result = Connection._result(hit, places)
                # What was found by its sum has no words to mark in it.
                bill = self._ocost_bill([move])
                documents.append({**result, "passages": [], "bill": bill})
            told[line.id] = {"said": said, "sure": sure, "documents": documents}
        return told

    @api.readonly
    def ocost_look(self, query: str) -> list[Json]:
        """Documents of suppliers a person looks for themselves, those of this
        payment's amount first."""
        self.ensure_one()
        found = self.env["ocost.connection"].search_documents(
            query, read=True, more={"direction": "incoming"}
        )
        amount = format_amount(self.env, *reversed(self._ocost_sum()))
        bills = [
            {**r, "same": r["amount"] == amount}
            for r in found["results"]
            if r["kind"] in BILLS
        ]
        return sorted(bills, key=lambda r: not r["same"])

    @api.readonly
    def ocost_payments(self, query: str = "", attachment_ids: Ids = ()) -> list[Json]:
        """Other payments of this account nothing is booked for, those of these
        documents' amount first (`same`). Of no payment: those of every account
        of the documents' company."""
        self.check_access("read")
        words = (query or "").strip()
        chosen = self._ocost_chosen(attachment_ids) if attachment_ids else []
        domain = [("journal_id", "=", self.journal_id.id)]
        if not self:
            companies = self.env.companies
            if chosen:
                connection = chosen[0][0].connection_id
                companies = companies.filtered(
                    lambda c: connection._for_company(c) == connection
                )
            domain = [("company_id", "in", companies.ids)]
        domain += [("is_reconciled", "=", False), ("id", "!=", self.id)]
        if words:
            names = ("payment_ref", "partner_name", "partner_id")
            named: list[list] = [[(name, "ilike", words)] for name in names]
            if re.fullmatch(r"-?[\d.,' ]+", words):
                named.append([("amount", "in", self._ocost_read(words))])
            domain += OR(named)
        same = self.browse()
        if chosen:
            owed = round(self._ocost_owed([document for _row, document in chosen]), 2)
            if not self:  # bills are paid by what goes out, a credit comes in
                domain += [("amount", "<" if owed > 0 else ">", 0)]
            asked = [*domain, ("amount", "=", owed if self.amount > 0 else -owed)]
            same = self.search(asked, limit=SHOWN, order="internal_index desc")
        lines = self.search(domain, limit=SHOWN, order="internal_index desc")
        lines = same | lines
        return [
            {**line._ocost_payment(), "same": line in same} for line in lines[:SHOWN]
        ]

    @api.model
    def _ocost_read(self, amount: str) -> list[float]:
        """A sum as a person types it, coming in or going out: 1.166,49 and
        1,166.49 are one."""
        whole, cents = re.fullmatch(r"(.*?)(?:[.,](\d{1,2}))?", amount.strip()).groups()
        value = float(f"{re.sub(r'[^0-9]', '', whole) or 0}.{cents or 0}")
        return [value, -value]

    def _ocost_payment(self) -> Json:
        name = self.partner_id.name or self.partner_name or ""
        return {
            "id": self.id,
            "amount": format_amount(self.env, self.amount, self.currency_id),
            "date": format_date(self.env, self.date),
            "name": name,
            "text": self.payment_ref or "",
        }

    @api.readonly
    def ocost_compare(self, attachment_ids: Ids) -> Json:
        """The documents a person looks at for this payment, beside it."""
        chosen = self._ocost_chosen(attachment_ids)
        return {
            "payment": self._ocost_payment(),
            "checks": self._ocost_checks([document for _row, document in chosen]),
            "bill": self._ocost_bill([row._its_bill() for row, _document in chosen]),
        }

    def ocost_book(self, attachment_ids: Ids, checked: bool = False) -> Json:
        """The documents a person chose for this payment: `lines` of their
        bills, for Odoo's own form of the payment, where they validate. Odoo 18
        matches posted bills only and none is ever posted here: a draft, made now
        where there is none, waits for a person. Where something doesn't fit,
        they see it first (`checked`)."""
        self.check_access("write")
        self.env["account.move"].check_access("create")
        chosen = self._ocost_chosen(attachment_ids)
        checks = self._ocost_checks([document for _row, document in chosen])
        if not checked and any(c["fits"] == "off" for c in checks):
            return {"checks": checks}
        moves = self.env["account.move"]
        lines = self.env["account.move.line"]
        for row, document in chosen:
            move = row._bill_for(self, document)
            move.check_access("write")
            unpaid = move._ocost_unpaid()
            if not unpaid:
                raise UserError(
                    self.env._("This is booked and paid already: %s", move.ref)
                )
            moves |= move
            lines |= unpaid
        posted = all(move.state == "posted" for move in moves)
        return {
            "ids": moves.ids,
            "name": ", ".join(m.display_name or "" for m in moves),
            "lines": lines.ids if posted else [],
        }

    @api.model
    def _ocost_bill(self, moves: list) -> str | Literal[False]:
        """How far the documents' bills are: all `posted`, a `draft` among them,
        or one that isn't there yet."""
        states = [move.sudo().state if move else False for move in moves]
        if not all(states):
            return False
        return "posted" if set(states) == {"posted"} else "draft"

    def _ocost_chosen(self, attachment_ids: Ids) -> list[tuple]:
        """The files, where this person may open them and they can still be
        booked for this payment, or for one still to be found, and what Ocost
        read of each."""
        ids = [attachment_ids] if isinstance(attachment_ids, int) else attachment_ids
        chosen = [self._ocost_one(i, len(ids) > 1) for i in ids]
        if not self:
            return chosen
        self.ensure_one()
        wanted = self._ocost_wanted()
        if not any(BILLS[document["kind"]] == wanted for _row, document in chosen):
            raise UserError(self._ocost_no())
        return chosen

    def _ocost_one(self, attachment_id: int, several: bool) -> tuple:
        connections = self.env["ocost.connection"]
        connections._only_employees()
        rows = self._ocost_rows([*connections._readable([attachment_id]).values()])
        # Of the payment's company; before there is one, of any the person is in.
        own = connections.browse()
        for company in self.company_id or self.env.companies:
            own |= connections._for_company(company)
        row = rows.filtered(lambda r: r.ocost_id and r.connection_id in own)[:1]
        document = {}
        if row and (not self or self._ocost_open()):
            try:
                client = own.filtered(lambda c: c == row.connection_id)._client()
                document = client.document(row.ocost_id)
            except OcostError as e:
                _logger.info("Ocost: a document wasn't told (%s)", e.kind)
        move_type = BILLS.get(document.get("kind"))
        # A credit note may be taken off the bills it is paid with.
        if (
            not move_type
            or (self and move_type != self._ocost_wanted() and not several)
            or not rows._may_be_booked(move_type)
            or document.get("direction") != "incoming"
            or (document.get("totals") or {}).get("gross") is None
        ):
            raise UserError(self._ocost_no())
        return row, document

    def _ocost_no(self) -> str:
        return self.env._(
            "This document can't go on the payment: it isn't an open bill, "
            "or Ocost doesn't answer just now."
        )

    # What was found

    def _ocost_found(self) -> dict:
        """{line: (what fits, whether it is sure, [(hit, places, its bill)])}.
        Of the payments Ocost has it says itself; else, and where it finds
        none, the documents of the same amount are looked at here."""
        connections = self.env["ocost.connection"]
        connections._only_employees()
        groups = defaultdict(self.browse)
        for line in self:
            connection = connections._for_company(line.company_id)
            if connection.state == "on" and line._ocost_open():
                groups[connection, line._ocost_sum()[0]] |= line
        found, until = {}, time.monotonic() + BUDGET
        matched = {}
        for connection in {connection for connection, _currency in groups}:
            matched |= self._ocost_matched(connection)
        for (connection, currency), lines in groups.items():
            found |= {x: matched[x] for x in lines if x in matched and matched[x][2]}
            lines -= self.browse([x.id for x in found])
            if not lines:
                continue
            asked = {
                "q": "over 0",  # Anything with an amount; which one is said below.
                "read": "true",
                "direction": "incoming",
                "currency": currency.name,
                "since": (min(lines.mapped("date")) - BEFORE).isoformat(),
                "until": (max(lines.mapped("date")) + AFTER).isoformat(),
            }
            sums = sorted({line._ocost_sum()[1] for line in lines} - {0})
            try:
                hits = self._ocost_ask(
                    connection._client(), asked, sums, currency, until
                )
            except OcostError as e:
                _logger.info("Ocost: no documents for payments (%s)", e.kind)
                continue
            allowed = connection._allowed(
                connection, [h for some in hits.values() for h in some]
            )
            for line in lines:
                if (some := hits.get(line._ocost_sum()[1])) is not None:
                    said, sure, documents = line._ocost_choice(some, allowed)
                    # Ocost looked at all it knows, and is not sure of any.
                    found[line] = said, sure and line not in matched, documents
        return found

    def _ocost_matched(self, connection) -> dict:
        """What Ocost's own matching says of the payments it has: by numbers,
        accounts, names, discounts, several bills at once, other currencies,
        and what people matched before."""
        # sudo: which payments it has; the person has them on their page.
        rows = (
            self.env["ocost.bank.line"]
            .sudo()
            .search(
                [("connection_id", "=", connection.id), ("line_id", "in", self.ids)]
            )
        )
        lines = {row.ref: self.browse(row.line_id.id) for row in rows}
        told, refs = [], list(lines)
        try:
            for start in range(0, len(refs), ASKED):
                told += connection._client().bank_matches(refs[start : start + ASKED])
        except OcostError as e:
            _logger.info("Ocost: no matches for payments (%s)", e.kind)
        hits = [document for match in told for document in match["documents"]]
        allowed = connection._allowed(connection, hits)
        return {
            line: line._ocost_suggested(match, allowed)
            for match in told
            if (line := lines.get(match["line"]))
        }

    def _ocost_suggested(self, match: Json, allowed: dict) -> tuple:
        found = []
        for hit in match["documents"]:
            places = allowed.get(hit["file_id"])
            rows = self._ocost_rows(places or [])
            move_type = BILLS.get(hit.get("kind"))
            if places and move_type and rows._may_be_booked(move_type):
                found.append((hit, places, rows._its_bill()))
        if not found:
            return self.env._("No document found"), False, []
        # One of several this person may not see: what is left isn't all it paid.
        sure = match["sure"] and len(found) == len(match["documents"])
        if len(found) > 1:
            many = (
                self.env._("Paid together: %s documents.", len(found))
                if sure
                else self.env._("One of these %s documents, says Ocost.", len(found))
            )
            return many, sure, found
        return self._ocost_why(match, found[0][0], sure), sure, found

    def _ocost_why(self, match: Json, hit: Json, sure: bool) -> str:
        amounts = {
            "exact": self.env._("amount"),
            "skonto": self.env._("amount less the discount"),
            "charges": self.env._("amount but for bank charges"),
            "fx": self.env._("amount at the day's rate"),
        }
        why = [
            self.env._("number") if hit.get("named") else "",
            self.env._("supplier") if hit.get("payee") else "",
            amounts.get(hit.get("amount"), ""),
            self.env._("matched like this before") if match.get("learned") else "",
        ]
        said = ", ".join(x for x in why if x)
        if sure:
            return self.env._("Fits: %s.", said)
        if said:
            return self.env._("Fits: %s. Please check.", said)
        return self.env._("Ocost thinks of this one. Please check.")

    def _ocost_told(self) -> Json:
        """This payment as Ocost keeps it."""
        currency = self.currency_id
        lines = self.sudo().line_ids
        bills = lines.matched_debit_ids.debit_move_id.move_id
        bills |= lines.matched_credit_ids.credit_move_id.move_id
        # sudo: which files Ocost has of its bills.
        files = (
            self.env["ocost.file"]
            .sudo()
            .search(
                [
                    ("res_model", "=", "account.move"),
                    ("res_id", "in", bills.ids),
                    ("ocost_id", "!=", False),
                ],
                limit=ASKED,
            )
        )
        name = self.partner_name or self.partner_id.name or ""
        return {
            "ref": self.env["ocost.bank.line"]._ref(self.id),
            "date": self.date.isoformat(),
            "amount": f"{self.amount:.{currency.decimal_places}f}",
            "currency": currency.name,
            "purpose": (self.payment_ref or "")[:2000] or None,
            "booking_text": (self.transaction_type or "")[:200] or None,
            "name": name[:300] or None,
            "iban": (sanitize_account_number(self.account_number) or "")[:50] or None,
            "matched": self.is_reconciled,
            "files": sorted(set(files.mapped("ocost_id")))
            if self.is_reconciled
            else [],
        }

    def _ocost_open(self) -> bool:
        """Whether nothing is on it yet."""
        return not self.is_reconciled and not self._seek_for_lines()[2]

    def _ocost_wanted(self) -> str:
        return "in_refund" if self.amount > 0 else "in_invoice"

    def _ocost_sum(self):
        """What was paid, in the currency it was paid in."""
        if self.foreign_currency_id:
            return self.foreign_currency_id, abs(self.amount_currency)
        return self.currency_id, abs(self.amount)

    @api.model
    def _ocost_ask(
        self, client: Client, asked: Json, sums: list[float], currency, until: float
    ) -> dict[float, list[Json]]:
        """{sum: the documents of exactly it}. All sums are one question, and
        two where one page doesn't hold the answer: Ocost answers few a minute."""
        if not sums or time.monotonic() > until:
            return {}
        low, high = (f"{x:.{currency.decimal_places}f}" for x in (sums[0], sums[-1]))
        page = client.search(
            {**asked, "gross_min": low, "gross_max": high, "limit": PAGE, "offset": 0}
        )
        hits = page.get("results", [])
        if len(hits) == PAGE and len(sums) > 1:
            half = len(sums) // 2
            return {
                **self._ocost_ask(client, asked, sums[:half], currency, until),
                **self._ocost_ask(client, asked, sums[half:], currency, until),
            }
        return {
            one: [
                h
                for h in hits
                if currency.compare_amounts(h.get("gross") or 0, one) == 0
            ]
            for one in sums
        }

    def _ocost_choice(self, hits: list[Json], allowed: dict) -> tuple:
        """Which of the documents with this payment's amount it can have been
        for, nearest in time first, and how sure that is."""
        wanted = self._ocost_wanted()
        by_number, gone = {}, set()
        for hit in hits:
            day = fields.Date.to_date(hit.get("issue_date"))
            places = allowed.get(hit.get("file_id"))
            if (
                BILLS.get(hit.get("kind")) != wanted
                or not places
                or not day
                or not self.date - BEFORE <= day <= self.date + AFTER
            ):
                continue
            # One invoice, sent by mail and downloaded, is one.
            number = _plain(hit.get("number"))
            key = (_plain(hit.get("seller")), number) if number else hit["file_id"]
            rows = self._ocost_rows(places)
            move = rows._its_bill()
            if not rows._may_be_booked(wanted):
                gone.add(key)
            elif move or key not in by_number:
                by_number[key] = (hit, places, move)
        found = [f for key, f in by_number.items() if key not in gone]

        def away(one):
            return abs(fields.Date.to_date(one[0]["issue_date"]) - self.date)

        found.sort(key=away)
        named = [f for f in found if self._ocost_names(f[0].get("seller"))]
        quoted = [f for f in found if self._ocost_quotes(f[0].get("number"))]
        near = [f for f in named if away(f) <= AROUND]
        other = found and not quoted and self._ocost_cites()
        if len(quoted) == 1:
            return self.env._("Number and amount fit."), True, quoted
        if other:
            said = self.env._("The payment names %s, another number.", other)
            return said, False, found[:SHOWN]
        if len(near) == 1:
            return self.env._("Supplier, amount and date fit."), True, near
        found = (named or found)[:SHOWN]
        if not found:
            return self.env._("No document found"), False, []
        if len(found) > 1:
            many = self.env._("%s documents with this amount: you choose.", len(found))
            return many, False, found
        if named:
            return (
                self.env._("Supplier and amount fit, please check the date."),
                False,
                found,
            )
        return self.env._("Only the amount fits."), False, found

    def _ocost_quotes(self, number: str | None) -> bool:
        """Whether the payment names this number, also without its letters:
        2026-0044 is RE-2026-0044."""
        whole, said = _plain(number), _keys(self.payment_ref)
        bare = re.sub(r"^[^\W\d_]+", "", whole)
        return any(_numbered(n) and n in said for n in (whole, bare))

    def _ocost_cites(self) -> str | None:
        """The invoice number a payment names, whichever it is."""
        for found in CITED.findall(DATES.sub(" ", self.payment_ref or "")):
            number = found.rstrip("/-")
            if _numbered(_plain(number)) and not PERIOD.fullmatch(number):
                return number
        return None

    def _ocost_names(self, seller: str | None) -> bool:
        """Whether the bank's words, or the partner chosen here, name this
        company: "HETZNER ONLINE" for "Hetzner Online GmbH"."""
        said = [self.partner_name, self.partner_id.name, self.payment_ref]
        said = _plain(" ".join(x for x in said if x))
        words = {w.casefold() for w in re.findall(r"\w{3,}", seller or "")} - COMMON
        return any(w in said for w in words) or (
            bool(seller) and _plain(seller) in said
        )

    @api.model
    def _ocost_rows(self, places: list[tuple]):
        # sudo: which file this is, for a person who may open it.
        ids = [attachment.id for attachment, _record in places]
        return self.env["ocost.file"].sudo().search([("attachment", "in", ids)])

    # A payment beside one document

    def _ocost_checks(self, documents: list[Json]) -> list[Json]:
        """What of them is the same (`exact`), what differs and still `fits`,
        and what is `off`; nothing is said where one side is silent. Of several
        documents each check says the one that fits worst."""
        worst: dict[str, Json] = {}
        for document in documents:
            for check in self._ocost_beside(document):
                held = worst.setdefault(check["name"], check)
                if FITS.index(check["fits"]) < FITS.index(held["fits"]):
                    worst[check["name"]] = check
        return [
            self._ocost_check_sum(documents),
            *self._ocost_check_number(documents),
            *worst.values(),
        ]

    def _ocost_check_number(self, documents: list[Json]) -> list[Json]:
        numbers = [d["number"] for d in documents if d.get("number")]
        same = any(self._ocost_quotes(n) for n in numbers)
        cites = self._ocost_cites()
        if not same and not cites:
            return []
        return [
            {
                "name": self.env._("Number"),
                "fits": "exact" if same else "off",
                "paid": self.payment_ref if same else cites,
                "asked": ", ".join(numbers),
                "said": self.env._("in the payment's text")
                if same
                else self.env._("another number"),
            }
        ]

    def _ocost_beside(self, document: Json) -> list[Json]:
        seller = (document.get("seller") or {}).get("name") or ""
        checks = []
        if day := fields.Date.to_date(document.get("issue_date")):
            due = fields.Date.to_date(document.get("due_date")) or day
            days = (self.date - day).days
            fits = day - AFTER <= self.date <= max(day, due) + BEFORE
            checks.append(
                {
                    "name": self.env._("Date"),
                    "fits": ("fits" if days else "exact") if fits else "off",
                    "paid": format_date(self.env, self.date),
                    "asked": format_date(self.env, day),
                    "said": self.env._("days later: %s", days)
                    if days > 0
                    else self.env._("days earlier: %s", -days)
                    if days
                    else self.env._("the same day"),
                }
            )
        paid = self.partner_id.name or self.partner_name or self.payment_ref or ""
        same = _plain(paid) == _plain(seller)
        fits = same or self._ocost_names(seller)
        checks.append(
            {
                "name": self.env._("Payee") if self.amount < 0 else self.env._("Payer"),
                "fits": "exact" if same else "fits" if fits else "off",
                "paid": paid,
                "asked": seller,
                "said": self.env._("the same")
                if same
                else self.env._("the same company")
                if fits
                else self.env._("somebody else"),
            }
        )
        return checks + self._ocost_check_account(document)

    def _ocost_owed(self, documents: list[Json]) -> float:
        """What they come to, a credit note taken off the bills beside it."""
        wanted = self._ocost_wanted()
        return sum(
            d["totals"]["gross"] * (1 if BILLS[d["kind"]] == wanted else -1)
            for d in documents
        )

    def _ocost_check_sum(self, documents: list[Json]) -> Json:
        currency, paid = self._ocost_sum()
        gross = self._ocost_owed(documents)
        codes = {d.get("currency") or currency.name for d in documents}
        same = codes == {currency.name}
        off = gross - paid if same else 0
        fits = "exact" if same and currency.is_zero(off) else "off"
        if not same:
            said = self.env._("another currency")
        elif currency.is_zero(off):
            said = self.env._("the same")
        elif len(documents) == 1 and self._ocost_discount(documents[0], paid):
            less = format_amount(self.env, off, currency)
            fits, said = "fits", self.env._("less the discount: %s", less)
        elif off > 0:
            said = self.env._("%s too little", format_amount(self.env, off, currency))
        else:
            said = self.env._("%s too much", format_amount(self.env, -off, currency))
        return {
            "name": self.env._("Amount"),
            "fits": fits,
            "paid": format_amount(self.env, paid, currency),
            "asked": format_amount(self.env, gross, currency)
            if same
            else f"{gross} {', '.join(sorted(codes))}",
            "said": said,
        }

    def _ocost_discount(self, document: Json, paid: float) -> bool:
        """Whether the payment is the amount less an early payment discount,
        within its days."""
        gross = document["totals"]["gross"]
        for one in document.get("early_payment_discounts") or []:
            last = fields.Date.to_date(one.get("due_date"))
            less = (one.get("base_amount") or gross) * one["percent"] / 100
            if last and self.date <= last and abs(gross - less - paid) < 0.015:
                return True
        return False

    def _ocost_check_account(self, document: Json) -> list[Json]:
        """Paid into the account the document names, else into another: its
        bank details may have been changed on the way."""
        paid = sanitize_account_number(self.account_number) or ""
        payment = document.get("payment") or {}
        asked = sanitize_account_number(payment.get("iban") or "")
        debit = DEBIT.search(f"{self.transaction_type or ''} {self.payment_ref or ''}")
        if not paid or not asked or (debit and paid != asked):
            return []
        known = self.partner_id.commercial_partner_id.bank_ids
        fits = paid in known.mapped("sanitized_acc_number")
        return [
            {
                "name": self.env._("Account"),
                "fits": "exact" if paid == asked else "fits" if fits else "off",
                "paid": paid,
                "asked": asked,
                "said": self.env._("as the document names it")
                if paid == asked
                else self.env._("known in Odoo, another than on the document")
                if fits
                else self.env._("another: check for changed bank details"),
            }
        ]

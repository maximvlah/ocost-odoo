import logging
import re
import time
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_amount, format_date

from odoo.addons.base.models.res_bank import sanitize_account_number
from odoo.addons.ocost.client import Client, Json, OcostError
from odoo.addons.ocost.models.search import BUDGET, PAGE
from odoo.addons.ocost_account.models.file import BILLS

_logger = logging.getLogger(__name__)

# These, and what a payment cites, are Ocost's own rules (its `matching.py`).
BEFORE, AFTER = timedelta(days=120), timedelta(days=7)
AROUND = timedelta(days=10)  # Less than half of what is paid every month.
SHOWN = 8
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
                documents.append({**result, "passages": [], "bill": bool(move)})
            told[line.id] = {"said": said, "sure": sure, "documents": documents}
        return told

    @api.readonly
    def ocost_compare(self, attachment_id: int) -> Json:
        """A document a person looks at for this payment, beside it."""
        row, document = self._ocost_chosen(attachment_id)
        return {"checks": self._ocost_checks(document), "bill": bool(row._its_bill())}

    def ocost_book(self, attachment_id: int, checked: bool = False) -> Json:
        """The document a person chose for this payment: its draft bill, made
        now if there is none, goes on the payment. The bill is never posted.
        Where something doesn't fit, they see it first (`checked`)."""
        self.check_access("write")
        self.env["account.move"].check_access("create")
        row, document = self._ocost_chosen(attachment_id)
        checks = self._ocost_checks(document)
        if not checked and any(c["fits"] == "off" for c in checks):
            return {"checks": checks, "bill": bool(row._its_bill())}
        move = row._bill_for(self, document)
        move.check_access("write")
        lines = move._ocost_unpaid()
        if not lines:
            raise UserError(self.env._("This is booked and paid already: %s", move.ref))
        self.set_line_bank_statement_line(lines.ids)
        return {"id": move.id, "name": move.display_name}

    def _ocost_chosen(self, attachment_id: int) -> tuple:
        """The file, where this person may open it and it can still be booked
        for this payment, and what Ocost read of it."""
        self.ensure_one()
        connections = self.env["ocost.connection"]
        connections._only_employees()
        connection = connections._for_company(self.company_id)
        rows = self._ocost_rows([*connections._readable([attachment_id]).values()])
        row = rows.filtered(lambda r: r.ocost_id and r.connection_id == connection)[:1]
        wanted, document = self._ocost_wanted(), {}
        if row and self._ocost_open() and rows._may_be_booked(wanted):
            try:
                document = connection._client().document(row.ocost_id)
            except OcostError as e:
                _logger.info("Ocost: a document wasn't told (%s)", e.kind)
        if (
            BILLS.get(document.get("kind")) != wanted
            or document.get("direction") != "incoming"
            or (document.get("totals") or {}).get("gross") is None
        ):
            raise UserError(
                self.env._(
                    "This document can't go on the payment: it isn't an open bill, "
                    "or Ocost doesn't answer just now."
                )
            )
        return row, document

    # What was found

    def _ocost_found(self) -> dict:
        """{line: (what fits, whether it is sure, [(hit, places, its bill)])}"""
        connections = self.env["ocost.connection"]
        connections._only_employees()
        groups = defaultdict(self.browse)
        for line in self:
            connection = connections._for_company(line.company_id)
            if connection.state == "on" and line._ocost_open():
                groups[connection, line._ocost_sum()[0]] |= line
        found, until = {}, time.monotonic() + BUDGET
        for (connection, currency), lines in groups.items():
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
                    found[line] = line._ocost_choice(some, allowed)
        return found

    def _ocost_open(self) -> bool:
        """Whether nothing is on it yet."""
        return not self.is_reconciled and not self._seek_for_lines()[2]

    def _ocost_wanted(self) -> str:
        return "in_invoice" if self.amount < 0 else "in_refund"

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

    def _ocost_checks(self, document: Json) -> list[Json]:
        """What of them is the same (`exact`), what differs and still `fits`,
        and what is `off`; nothing is said where one side is silent."""
        seller = (document.get("seller") or {}).get("name") or ""
        number = document.get("number") or ""
        checks = [self._ocost_check_sum(document)]
        cites = self._ocost_cites()
        if self._ocost_quotes(number) or cites:
            same = self._ocost_quotes(number)
            checks.append(
                {
                    "name": self.env._("Number"),
                    "fits": "exact" if same else "off",
                    "paid": self.payment_ref if same else cites,
                    "asked": number,
                    "said": self.env._("in the payment's text")
                    if same
                    else self.env._("another number"),
                }
            )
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

    def _ocost_check_sum(self, document: Json) -> Json:
        currency, paid = self._ocost_sum()
        gross = document["totals"]["gross"]
        code = document.get("currency") or currency.name
        same = code == currency.name
        off = gross - paid if same else 0
        if not same:
            said = self.env._("another currency")
        elif currency.is_zero(off):
            said = self.env._("the same")
        elif off > 0:
            said = self.env._("%s too little", format_amount(self.env, off, currency))
        else:
            said = self.env._("%s too much", format_amount(self.env, -off, currency))
        return {
            "name": self.env._("Amount"),
            "fits": "exact" if same and currency.is_zero(off) else "off",
            "paid": format_amount(self.env, paid, currency),
            "asked": format_amount(self.env, gross, currency)
            if same
            else f"{gross} {code}",
            "said": said,
        }

    def _ocost_check_account(self, document: Json) -> list[Json]:
        """Paid into the account the document names, else into another: its
        bank details may have been changed on the way."""
        paid = (self.sanitized_account_number or "").upper()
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

from odoo import fields, models

from odoo.addons.ocost.client import Json, OcostError

SETTINGS = {"bills_since", "customer_invoices"}
# The numbers that name one company in their country, the likeliest to be its
# "Company ID" in Odoo first. No register entry: HRB 1234 is one in every court.
NUMBERS = (
    "UA_EDRPOU",
    "UA_RNOKPP",
    "PL_KRS",
    "PL_REGON",
    "PL_NIP",
    "GB_CRN",
    "FR_SIREN",
    "FR_SIRET",
    "CZ_ICO",
    "RO_CUI",
    "NO_ORGNR",
    "FI_YTUNNUS",
    "US_EIN",
    "MD_IDNO",
)


def numbers(party: Json) -> list[tuple[str, str]]:
    """A company's numbers whose check digit holds: (country, number)."""
    found = {
        x["scheme"]: x["value"]
        for x in party.get("identifiers") or []
        if x.get("valid") and x["scheme"] in NUMBERS
    }
    return [(s[:2], found[s]) for s in NUMBERS if s in found]


class OcostConnection(models.Model):
    _inherit = "ocost.connection"

    bills_since = fields.Date(
        string="Older invoices from",
        help="Invoices that were in Ocost before you connected become drafts too, from "
        "this invoice date on. Empty: they stay in the folder.",
    )
    customer_invoices = fields.Boolean(
        help="Your invoices to customers become drafts too, with their own numbers. "
        "Otherwise they stay in the folder.",
    )
    make_partners = fields.Boolean(
        string="Add missing suppliers and customers",
        help="One that Odoo doesn't know is added when an invoice becomes a draft, "
        "found again by its VAT ID or company number. Without either the draft has "
        "none.",
    )
    partner_logos = fields.Boolean(
        string="Logos of suppliers and customers",
        default=True,
        help="One without a picture gets its logo from Ocost, found by its VAT ID or "
        "company number. A picture you set or remove stays as you left it.",
    )
    logos_at = fields.Datetime(help="When it last asked for logos; empty: next.")

    def write(self, vals):
        res = super().write(vals)
        if SETTINGS & vals.keys():
            # sudo: the job's own lines; the write above checked the rights.
            rows = self.env["ocost.file"].sudo()
            rows.search([("connection_id", "in", self.ids)])._ask_for_drafts()
        if vals.get("partner_logos"):
            self.sudo().logos_at = False  # sudo: the job's own field, as above.
        return res

    def _partners(self, party: Json):
        """All of this company's partners with a VAT ID, else those with one of
        the numbers of its country; never by a name."""
        Partner = self.env["res.partner"]
        mine = Partner._check_company_domain(self.company_id)
        vat = "".join((party.get("vat_id") or "").split()).upper()
        found = Partner
        if vat:
            found = Partner.search([("vat", "=ilike", vat), *mine])
        for country, number in numbers(party):
            if found:
                break
            found = Partner.search(
                [
                    ("country_id.code", "=", country),
                    "|",
                    ("company_registry", "=", number),
                    ("vat", "in", (number, country + number)),
                    *mine,
                ]
            )
        return found

    def _fetch(self) -> bool:
        done = super()._fetch()
        asked = self.logos_at and self._recent(self.logos_at)
        if done and self.partner_logos and not asked:
            self._bring_logos()
        return done

    def _bring_logos(self) -> None:
        """Once a day, and after a partner was added: each partner without a
        picture its logo, and a newer one in place of Ocost's own."""
        self.logos_at = fields.Datetime.now()
        try:
            client = self._client()
            for logo in client.logos():
                partners = self._partners(logo).commercial_partner_id
                partners = partners.filtered(lambda p, i=logo["id"]: p._ocost_wants(i))
                if not partners:
                    continue
                png = client.logo(logo["id"])
                for partner in partners:
                    partner._ocost_give(logo["id"], png)
                self.env["ir.cron"]._commit_progress()
        except OcostError as e:
            if e.status not in (403, 404):  # an older Ocost has none
                self.logos_at = False
                self._failed(e)

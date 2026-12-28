import logging
import time
from datetime import timedelta

from odoo import api, fields, models
from odoo.tools import SQL

from odoo.addons.ocost.client import BOOKS, Json, OcostError

_logger = logging.getLogger(__name__)

LINES = 100  # The most Ocost takes at once.
ASKED = 50  # and answers about.
BACK = timedelta(days=365)
BANK_OFF = "urn:ocost:bank:off"
NOT_OURS = "urn:ocost:bank:not_ours"
LONGEST = 600  # Seconds one run of the job may take.


class AccountJournal(models.Model):
    _inherit = "account.journal"

    ocost_bank = fields.Boolean(
        "Find bills with Ocost", copy=False, groups="base.group_system"
    )
    ocost_problem = fields.Char(readonly=True, copy=False, groups="base.group_system")

    def write(self, vals):
        res = super().write(vals)
        if "ocost_bank" in vals:
            self.env.ref("ocost_bank.cron_tell").sudo()._trigger()
        return res

    def _ocost_account(self) -> Json:
        bank = self.bank_account_id
        return {
            "ref": f"{self._name},{self.id}",
            "name": self.name[:200],
            "iban": bank.sanitized_acc_number if bank.acc_type == "iban" else None,
            "currency": (self.currency_id or self.company_id.currency_id).name,
        }

    def _ocost_said(self, error: OcostError) -> str:
        """Why Ocost takes no payments of this account."""
        return {
            BANK_OFF: self.env._("Bank statements are switched off in Ocost."),
            NOT_OURS: self.env._(
                "Somebody said in Ocost that this IBAN is none of the company's."
            ),
            BOOKS: self.env._(
                "In Ocost this company keeps its books in Ocost, which matches "
                "its bank itself. Say there that Odoo keeps them."
            ),
        }.get(error.urn, self.env._("Ocost didn't take these payments."))


class OcostBankLine(models.Model):
    """A payment Ocost has from here, as it was told. Odoo's lines are the
    truth: this only says what Ocost knows of them."""

    _name = "ocost.bank.line"
    _description = "Payment in Ocost"

    connection_id = fields.Many2one(
        "ocost.connection", required=True, ondelete="cascade", index=True
    )
    # Its journal and its line, which may be gone by now.
    account = fields.Char(required=True)
    ref = fields.Char(required=True)
    line_id = fields.Many2one(
        "account.bank.statement.line", ondelete="set null", index=True
    )
    stamp = fields.Char(help="When it last changed, and whether it was matched")

    _sql_constraints = [
        ("ref_uniq", "unique (connection_id, ref)", "A payment is told once.")
    ]

    @api.model
    def _cron_tell(self):
        until = time.monotonic() + LONGEST
        now = fields.Datetime.now()
        for connection in self.env["ocost.connection"].search([("state", "=", "on")]):
            if not connection.retry_at or connection.retry_at <= now:
                connection = connection._speaking()
                connection._alone(lambda c=connection: self._tell(c, until))
            self.env["ir.cron"]._commit_progress(1)

    @api.model
    def _tell(self, connection, until: float) -> None:
        """Every payment that is new, changed or gone since Ocost was told."""
        try:
            client = connection._client()
            journals = self.env["account.journal"].search([("ocost_bank", "=", True)])
            journals = journals.filtered(
                lambda j: connection._for_company(j.company_id) == connection
            )
            on = {j._ocost_account()["ref"] for j in journals}
            told = self.search([("connection_id", "=", connection.id)])
            for ref in {line.account or "" for line in told}:
                if ref not in on:
                    client.forget_bank_account(ref)
                    self.search(self._of(connection, ref)).unlink()
                    self.env["ir.cron"]._commit_progress()
            for journal in journals:
                self._tell_journal(connection, client, journal, until)
        except OcostError as e:
            connection._failed(e)

    @api.model
    def _of(self, connection, account: str) -> list:
        return [("connection_id", "=", connection.id), ("account", "=", account)]

    @api.model
    def _tell_journal(self, connection, client, journal, until: float) -> None:
        account = journal._ocost_account()
        while time.monotonic() < until:
            stamps = self._due(connection, journal)
            gone = self.search(
                [
                    *self._of(connection, account["ref"]),
                    "|",
                    ("line_id", "=", False),
                    "|",
                    ("line_id.move_id.state", "!=", "posted"),
                    ("line_id.journal_id", "!=", journal.id),
                ],
                limit=LINES,
            )
            if not stamps and not gone:
                break
            lines = self.env["account.bank.statement.line"].browse(stamps)
            try:
                client.set_bank_lines(
                    account, [x._ocost_told() for x in lines], gone.mapped("ref")
                )
            except OcostError as e:
                if e.kind != "refused":
                    raise
                _logger.info("Ocost: payments weren't taken (%s)", e)
                journal.ocost_problem = journal._ocost_said(e)
                return
            gone.unlink()
            self._keep(connection, account["ref"], stamps)
            journal.ocost_problem = False
            self.env["ir.cron"]._commit_progress()

    @api.model
    def _keep(self, connection, account: str, stamps: dict[int, str]) -> None:
        known = self.search(
            [("connection_id", "=", connection.id), ("line_id", "in", list(stamps))]
        )
        for row in known:
            row.stamp = stamps[row.line_id.id]
        self.create(
            [
                {
                    "connection_id": connection.id,
                    "account": account,
                    "ref": self._ref(line),
                    "line_id": line,
                    "stamp": stamp,
                }
                for line, stamp in stamps.items()
                if line not in known.line_id.ids
            ]
        )

    @api.model
    def _ref(self, line_id: int) -> str:
        return f"account.bank.statement.line,{line_id}"

    @api.model
    def _due(self, connection, journal) -> dict[int, str]:
        """{payment: its stamp} of those Ocost doesn't have as they are. In
        SQL: a stamp is as exact as the database's clock, the ORM's isn't."""
        self.env.flush_all()
        stamp = SQL("concat(greatest(l.write_date, m.write_date), l.is_reconciled)")
        rows = self.env.execute_query(
            SQL(
                """SELECT l.id, %(stamp)s
                     FROM account_bank_statement_line l
                     JOIN account_move m ON m.id = l.move_id
                LEFT JOIN ocost_bank_line r
                       ON r.line_id = l.id AND r.connection_id = %(connection)s
                    WHERE l.journal_id = %(journal)s AND m.state = 'posted'
                      AND m.date >= %(since)s AND r.stamp IS DISTINCT FROM %(stamp)s
                 ORDER BY m.date DESC, l.id DESC LIMIT %(most)s""",
                stamp=stamp,
                connection=connection.id,
                journal=journal.id,
                since=fields.Date.today() - BACK,
                most=LINES,
            )
        )
        return dict(rows)

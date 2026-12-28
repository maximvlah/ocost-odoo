import logging
import uuid
from datetime import datetime, timedelta
from typing import Literal

import pytz
from dateutil.parser import isoparse
from dateutil.relativedelta import relativedelta
from markupsafe import Markup
from psycopg2 import IntegrityError, OperationalError
from psycopg2.extensions import TransactionRollbackError

from odoo import api, fields, models, release, tools
from odoo.exceptions import AccessError, UserError
from odoo.fields import NO_ACCESS
from odoo.tools import format_date

from ..client import NOT_OPEN, Client, Json, OcostError, is_ours
from ..seal import seal, server_mark, unseal
from .scope import OWN

_logger = logging.getLogger(__name__)

NIGHT = (20, 6)  # From 8 in the evening to 6 in the morning, their time.
READ = ("read", "searchable")
PACE = timedelta(minutes=10)
GONE = "urn:ocost:events:gone"
DOCS_IN = ("de", "en", "es", "fr", "pl", "ro", "ru", "uk")


def minutes_left(left: int, done: int, took: timedelta) -> int:
    """How long `left` files take, where `done` of them `took` this long; the
    first minute counts whole, or a quick start promises too much."""
    return round(left * max(took.total_seconds() / 60, 1) / done)


class OcostConnection(models.Model):
    """One Odoo company and one business in Ocost."""

    _name = "ocost.connection"
    _description = "Connection to Ocost"
    _rec_name = "company_id"

    company_id = fields.Many2one(
        "res.company",
        required=True,
        readonly=True,
        ondelete="cascade",
        default=lambda self: self.env.company,
    )
    state = fields.Selection(
        [
            ("new", "Not connected"),
            ("asking", "Waiting for your yes in Ocost"),
            ("choosing", "Connected, nothing sent yet"),
            ("on", "Connected"),
            ("revoked", "Disconnected in Ocost"),
            ("copy", "Paused: this is a copy"),
        ],
        default="new",
        readonly=True,
        required=True,
    )
    # Nobody reads these through Odoo, an administrator neither: only this
    # module's own code, as superuser. So no export or call returns them.
    token = fields.Char(groups=NO_ACCESS, copy=False, exportable=False)
    device_code = fields.Char(groups=NO_ACCESS, copy=False, exportable=False)

    user_code = fields.Char(string="Code", readonly=True, copy=False)
    verification_url = fields.Char(readonly=True, copy=False)
    code_until = fields.Datetime(readonly=True, copy=False)
    poll_every = fields.Integer(default=5, readonly=True)
    poll_next = fields.Datetime(readonly=True)

    business_name = fields.Char(string="Business in Ocost", readonly=True)
    instance = fields.Char(readonly=True, copy=False)
    ocost_id = fields.Char(readonly=True, copy=False)
    connected_at = fields.Datetime(readonly=True)

    full_months = fields.Selection(
        [
            ("0", "None, only make them searchable"),
            ("3", "3 months"),
            ("6", "6 months"),
            ("12", "12 months"),
        ],
        string="Read in full",
        default="3",
        required=True,
        help="Files of these last months are read in full. Older ones can be found "
        "by their text, which costs less.",
    )
    at_night = fields.Boolean(
        string="At night only", help="Files that are there already go over at night."
    )
    plan_included = fields.Integer(readonly=True, copy=False)
    plan_left = fields.Integer(readonly=True, copy=False)
    plan_renews = fields.Date(
        readonly=True, copy=False, help="Empty while Ocost didn't say."
    )
    plan_choices = fields.Html(compute="_compute_plan", string="In your plan")
    plan_words = fields.Char(compute="_compute_plan")

    import_paused = fields.Boolean(readonly=True)
    import_next = fields.Integer(readonly=True, copy=False)
    import_done = fields.Boolean(readonly=True, copy=False)

    cursor = fields.Char(readonly=True, copy=False)
    list_cursor = fields.Char(readonly=True, copy=False)
    list_until = fields.Datetime(readonly=True, copy=False)
    looked_at = fields.Datetime(string="Last looked", readonly=True, copy=False)
    compared_at = fields.Datetime(string="Last compared", readonly=True, copy=False)
    compare_next = fields.Integer(readonly=True, copy=False)
    answered_at = fields.Datetime(
        readonly=True, copy=False, help="When many deleted files were last decided on."
    )
    retry_at = fields.Datetime(readonly=True, copy=False)
    fails = fields.Integer(readonly=True, copy=False)
    problem = fields.Char(readonly=True, copy=False)
    opens_soon = fields.Boolean(readonly=True, copy=False)

    shared = fields.Boolean(compute="_compute_shared")
    files_total = fields.Integer(compute="_compute_files", string="Files in Odoo")
    files_there = fields.Integer(compute="_compute_files", string="Searchable")
    files_waiting = fields.Integer(compute="_compute_files", string="On the way")
    scope_ids = fields.Many2many(
        "ocost.scope", compute="_compute_scope", inverse="_inverse_scope"
    )

    _sql_constraints = [
        (
            "company_uniq",
            "unique (company_id)",
            "A company has one connection to Ocost.",
        )
    ]

    # What the rest of Odoo asks, at every upload: kept in memory.

    @api.model
    @tools.ormcache()
    def _running(self) -> dict[int, int]:
        """The connections whose files go over, by company."""
        # sudo: every upload asks, whoever makes it.
        found = self.sudo().search([("state", "in", ("on", "revoked"))])
        return {c.company_id.id: c.id for c in found}

    @api.model
    def _for_company(self, company):
        """The connection of this company or of the one it is a branch of. A
        file of no company goes over only where there is one connection."""
        running = self._running()
        if not company:
            return self.browse(running.values() if len(running) == 1 else ()).sudo()
        for one in reversed(company.sudo().parent_ids):
            if one.id in running:
                return self.browse(running[one.id]).sudo()
        return self

    @api.model_create_multi
    def create(self, vals_list):
        res = super().create(vals_list)
        self.env.registry.clear_cache()
        return res

    def write(self, vals):
        res = super().write(vals)
        if "state" in vals:
            self.env.registry.clear_cache()
        return res

    def unlink(self):
        res = super().unlink()
        self.env.registry.clear_cache()
        return res

    def _speaking(self):
        """In the company's language: what a job writes is read by people."""
        lang = self.company_id.partner_id.lang
        return self.with_context(lang=lang) if lang else self

    # Which Odoo this is

    def _this_instance(self) -> str:
        """This database, on this server, and company. A copy has another
        name, another `database.uuid` or, restored elsewhere, another server's
        data folder, which no backup of a database holds."""
        self.ensure_one()
        # sudo: the database's own id, which only administrators may read.
        uid = self.env["ir.config_parameter"].sudo().get_param("database.uuid")
        parts = [uid, self.env.cr.dbname, str(self.company_id.id)]
        if self.env["ir.attachment"]._storage() == "file":
            # Its files lie in that folder, so it outlives a restart.
            parts.append(server_mark(self.env))
        return str(uuid.uuid5(uuid.NAMESPACE_OID, ":".join(parts)))

    def _client(self) -> Client:
        """The way to Ocost, or none: a copy of the database must not go on
        as the original, neither sending nor searching."""
        self.ensure_one()
        connection = self.sudo()  # the token
        if connection.state not in ("on", "choosing") or not connection.token:
            raise OcostError("revoked")
        # sudo: set by Odoo when it neutralizes a copy.
        params = self.env["ir.config_parameter"].sudo()
        if (
            params.get_param("database.is_neutralized")
            or connection.instance != connection._this_instance()
        ):
            raise OcostError("copy")
        return Client(unseal(self.env, connection.token))

    def _failed(self, error: OcostError) -> None:
        """A call that didn't work, said in plain words; when it is not this
        one file's fault, the connection waits, longer each time."""
        self.ensure_one()
        # Going as fast as Ocost lets it is no problem to show.
        self.problem = False if error.kind == "busy" else self._words(error)
        if error.kind == "revoked":
            self.state = "revoked"
            return
        if error.kind == "copy":
            self.state = "copy"
            return
        self.fails += 1
        wait = 0
        if error.kind == "busy":
            wait = error.retry_after
        elif error.kind == "offline" or self.fails >= 3:
            wait = min(30 * 2 ** min(self.fails, 7), 3600)
        if wait:
            self.retry_at = fields.Datetime.now() + timedelta(seconds=wait)
            self.env.ref("ocost.cron_send").sudo()._trigger(self.retry_at)

    def _worked(self):
        if self.fails or self.problem or self.retry_at:
            self.write({"fails": 0, "problem": False, "retry_at": False})

    @api.model
    def _words(self, error: OcostError) -> str:
        if error.kind == "offline":
            return self.env._(
                "Ocost can't be reached. Everything waits and goes over later."
            )
        if error.kind == "busy":
            return self.env._("Ocost asked to go slower. It goes on by itself.")
        if error.kind == "revoked":
            return self.env._(
                "The connection was ended in Ocost. Connect again to go on."
            )
        if error.kind == "copy":
            return self.env._("This database is a copy, so it doesn't sync.")
        if error.kind == "server":
            return self.env._("Ocost had a problem. It is tried again by itself.")
        return {
            403: self.env._("This connection may not do that in Ocost."),
            404: self.env._("Ocost doesn't have this file any more."),
            409: self.env._(
                "Ocost has this file where this connection may not see it."
            ),
            413: self.env._("Larger than 25 MB."),
            415: self.env._("A kind of file Ocost doesn't read."),
        }.get(error.status, self.env._("Ocost didn't take it."))

    # Connecting: a code to compare, no key to copy

    @api.model
    def action_settings(self):
        """The current company's connection, made on first use."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(self.env._("Only an administrator sets up Ocost."))
        connection = self.search([("company_id", "=", self.env.company.id)])
        if not connection:
            connection = self.create({"company_id": self.env.company.id})
        elif connection.state == "choosing":
            connection.sudo()._plan(prepare=False)  # perhaps days later
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Settings"),
            "res_model": self._name,
            "res_id": connection.id,
            "views": [(False, "form")],
        }

    def action_connect(self):
        self.ensure_one()
        self.check_access("write")
        # sudo: reads Odoo's own address and version for Ocost's page.
        sudo = self.sudo()
        module = sudo.env.ref("base.module_ocost")
        enterprise = sudo.env["ir.module.module"]._get("web_enterprise")
        instance = {
            "id": self._this_instance(),
            "url": sudo.get_base_url(),
            "version": release.series,
            "edition": "enterprise" if enterprise.state == "installed" else "community",
            "company": self.company_id.name,
            "company_id": str(self.company_id.id),
        }
        if self.company_id.vat:
            instance["vat_id"] = self.company_id.vat
        if sudo.env["ir.config_parameter"].get_param("database.is_neutralized"):
            raise UserError(
                self.env._("This is a test copy of a database. It stays apart.")
            )
        try:
            asked = Client().device(module.installed_version or None, instance)
        except OcostError as e:
            if e.error == NOT_OPEN:
                sudo.write({"opens_soon": True, "problem": False})
                return True
            raise UserError(self._words(e)) from None
        url = asked.get("verification_uri_complete") or asked["verification_uri"]
        if not is_ours(url):
            raise UserError(
                self.env._("Ocost answered with an address that isn't its own.")
            )
        now = fields.Datetime.now()
        sudo.write(
            {
                "state": "asking",
                "device_code": seal(self.env, asked["device_code"]),
                "user_code": asked["user_code"],
                "verification_url": url,
                "code_until": now + timedelta(seconds=int(asked["expires_in"])),
                "poll_every": int(asked.get("interval") or 5),
                "poll_next": now,
                "instance": instance["id"],
                "problem": False,
                "opens_soon": False,
            }
        )
        return True

    def action_docs(self):
        """The documentation, in the person's language if it is there."""
        lang = (self.env.lang or "")[:2]
        lang = lang if lang in DOCS_IN else "en"
        url = f"https://ocost.io/docs/{lang}/odoo"
        return {"type": "ir.actions.act_url", "url": url, "target": "new"}

    def poll(self):
        """Asks whether the owner said yes in Ocost; the state after it."""
        self.ensure_one()
        self.check_access("write")
        sudo = self.sudo()  # the device code
        now = fields.Datetime.now()
        waits = sudo.poll_next and sudo.poll_next > now
        if sudo.state != "asking" or not sudo.device_code or waits:
            return sudo.state
        sudo.poll_next = now + timedelta(seconds=sudo.poll_every)
        try:
            answer = Client().token(unseal(self.env, sudo.device_code))
        except OcostError as e:
            if e.error == "slow_down":
                sudo.poll_every += 5
            elif e.error == "authorization_pending" or e.kind in (
                "offline",
                "busy",
                "server",
            ):
                if not sudo.code_until or sudo.code_until < now:
                    sudo._ask_ended(
                        self.env._("The code has run out. Press Connect again.")
                    )
            elif e.error == NOT_OPEN:
                sudo._ask_ended(False)
                sudo.opens_soon = True
            elif e.error == "access_denied":
                sudo._ask_ended(self.env._("Refused in Ocost."))
            else:
                sudo._ask_ended(
                    self.env._("The code has run out. Press Connect again.")
                )
            return sudo.state
        business = answer.get("business") or {}
        if sudo.ocost_id != answer.get("connection_id"):
            # Another connection: what the former one knew says nothing here,
            # and its feed starts anew. The same one goes on where it was.
            sudo._forget_files()
            sudo.write(
                {
                    "cursor": False,
                    "connected_at": now,
                    "list_cursor": False,
                    "list_until": False,
                }
            )
        sudo.write(
            {
                "state": "choosing",
                "token": seal(self.env, answer["access_token"]),
                "business_name": business.get("name"),
                "ocost_id": answer.get("connection_id"),
                "fails": 0,
                "retry_at": False,
            }
        )
        sudo._ask_ended(False)
        self.env["ocost.scope"]._refresh()
        sudo._plan()
        return sudo.state

    # What the plan has room for, said before anything is sent

    def _plan(self, prepare: bool = True) -> None:
        """Asks how many documents are left, and prepares the longest time
        back that fits them. Without an answer nothing is said of numbers."""
        self.ensure_one()
        try:
            plan = self._client().allowance()
        except OcostError as e:
            _logger.info("Ocost: the plan wasn't told (%s)", e.kind)
            plan = {}
        if not plan.get("renews_on") or plan.get("left") is None:
            self.plan_renews = False
            return
        self.write(
            {
                "plan_included": plan.get("included") or 0,
                "plan_left": max(plan["left"], 0),
                "plan_renews": plan["renews_on"],
            }
        )
        if prepare:
            counts = self._plan_counts()
            fits = [m for m, count in counts.items() if count <= self.plan_left]
            self.full_months = max(fits, key=int)  # "None" always does

    def _plan_counts(self) -> dict[str, int]:
        """About how many documents each choice reads in full: the files that
        would, each once however often it hangs somewhere."""
        Attachment = self.env["ir.attachment"].sudo()  # counts, no contents
        now, counts = fields.Datetime.now(), {"0": 0}
        for months, _name in self._fields["full_months"].selection[1:]:
            since = now - relativedelta(months=int(months))
            [[count]] = Attachment._read_group(
                [*self._mine_domain(), ("create_date", ">=", since)],
                aggregates=["checksum:count_distinct"],
            )
            counts[months] = count
        return counts

    @api.depends("full_months", "plan_left", "plan_included", "plan_renews")
    def _compute_plan(self):
        for connection in self:
            connection.plan_choices = connection.plan_words = False
            if connection.state != "choosing" or not connection.plan_renews:
                continue
            counts, left = connection._plan_counts(), connection.plan_left
            names = dict(
                connection._fields["full_months"]._description_selection(self.env)
            )
            rows = Markup().join(
                Markup("<li>%s</li>")
                % self.env._("%(time)s: about %(count)s", time=names[m], count=count)
                for m, count in counts.items()
            )
            connection.plan_choices = Markup("<ul class='mb-0'>%s</ul>") % rows
            count = counts[connection.full_months or "0"]
            words = self.env._(
                "About %(count)s documents count in your plan. "
                "%(left)s of %(included)s are left this month.",
                count=count,
                left=left,
                included=connection.plan_included,
            )
            if count > left:
                words += " " + self.env._(
                    "The others wait and are read by themselves from %s.",
                    format_date(self.env, connection.plan_renews),
                )
            connection.plan_words = words

    def action_original(self):
        """Moved or renamed, not copied: an administrator says so."""
        self.ensure_one()
        self.check_access("write")
        sudo = self.sudo()  # whether there is still a token
        if sudo.state == "copy" and sudo.token:
            sudo.write(
                {"state": "on", "instance": self._this_instance(), "problem": False}
            )
            sudo._wake()

    def _ask_ended(self, problem: str | Literal[False]) -> None:
        self.write(
            {
                "state": "new" if self.state == "asking" else self.state,
                "device_code": False,
                "user_code": False,
                "verification_url": False,
                "problem": problem,
            }
        )

    def action_cancel(self):
        self.check_access("write")
        self.sudo()._ask_ended(False)

    def action_start(self):
        """The yes that lets files go over: nothing is sent before it."""
        self.ensure_one()
        self.check_access("write")
        if self.state != "choosing":
            return
        self.sudo().write(
            {"state": "on", "import_next": 0, "import_done": False, "compare_next": 0}
        )
        rows = self.env["ocost.file"].sudo()  # the job's lines, asked anew
        rows.search([("connection_id", "=", self.id)]).write(
            {"state": "todo", "next_try": fields.Datetime.now(), "told": False}
        )
        self._wake()

    def action_pause(self):
        self.check_access("write")
        for connection in self.sudo():
            connection.import_paused = not connection.import_paused
        self._wake()

    def _waiting(self):
        return self.env["ocost.file"].search(
            [("connection_id", "in", self.ids), ("deletion_waits", "=", True)]
        )

    def action_delete_too(self):
        """Many files were deleted in Ocost at once, and that was meant."""
        self.check_access("write")
        self.sudo()._waiting()._forgotten(sure=True)
        self.sudo().answered_at = fields.Datetime.now()

    def action_keep(self):
        """It was not meant: Odoo keeps them, and saying so brings each back
        in Ocost."""
        self.check_access("write")
        rows = self.sudo()._waiting()
        rows.write({"deletion_waits": False, "told": False})
        rows._again()
        self.sudo().answered_at = fields.Datetime.now()

    def action_disconnect(self):
        """Forgets the key here. What Ocost has stays there until somebody
        ends the connection in Ocost, which the message says."""
        self.check_access("write")
        sudo = self.sudo()  # the token
        sudo._forget_files()
        sudo.write(
            {
                "state": "new",
                "token": False,
                "device_code": False,
                "business_name": False,
                "ocost_id": False,
                "cursor": False,
                "problem": self.env._(
                    "Disconnected here. End it in Ocost under Settings too."
                ),
            }
        )

    def _forget_files(self):
        """What Ocost knew of the files. Those it brought that fit no record
        stay in their list: Odoo has them nowhere else."""
        rows = self.env["ocost.file"].search([("connection_id", "in", self.ids)])
        kept = rows.filtered(lambda r: r.res_model == OWN)
        kept.write({"ocost_id": False, "told": False, "withdrawn": False})
        (rows - kept).unlink()

    def action_folder(self):
        """The files that came from Ocost, in its folders."""
        return self.env["ir.actions.actions"]._for_xml_id("ocost.action_aside")

    def action_share(self):
        """Who sees the folder "Ocost": Odoo's administrators decide."""
        self.ensure_one()
        self.check_access("write")
        root = self.env["ocost.folder"].sudo()._root(self)  # made on first use
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Who sees the folder"),
            "res_model": "ocost.folder",
            "res_id": root.id,
            "views": [(False, "form")],
        }

    def _wake(self):
        # sudo: waking the job needs no right on scheduled actions.
        self.env.ref("ocost.cron_send").sudo()._trigger()

    # What the settings show

    def _compute_scope(self):
        scopes = self.env["ocost.scope"].search([])
        for connection in self:
            connection.scope_ids = scopes

    def _inverse_scope(self):
        """The switches write themselves (`ocost.scope`)."""

    def _compute_shared(self):
        """Whether an administrator let anybody else see a folder."""
        for connection in self:
            connection.shared = connection._is_shared()

    def _is_shared(self):
        folders = self.env["ocost.folder"].sudo()  # asked by administrators only
        folders = folders.search([("connection_id", "=", self.id)])
        return bool(folders.group_ids or folders.user_ids)

    def _pace(self) -> tuple[int, int | None]:
        """How many files are left, and how many minutes they take at the pace
        of the last ones; no minutes while nothing moves."""
        rows = self.env["ocost.file"].sudo()  # counts, for administrators only
        mine: list = [("connection_id", "=", self.id)]
        handled = rows.search_count(
            [*mine, ("attachment", "!=", False), ("state", "!=", "todo")]
        )
        coming = rows.search_count(
            [*mine, ("attachment", "=", False), ("state", "=", "todo")]
        )
        waiting = rows.search_count(
            [*mine, ("attachment", "!=", False), ("state", "=", "todo")]
        )
        left = coming + waiting
        if not self.import_done:
            left = max(left, self.files_total - handled + coming)
        since = fields.Datetime.now() - PACE
        lately = [*mine, ("state", "!=", "todo"), ("changed_at", ">=", since)]
        done = rows.search_count(lately)
        if not left or not done or not self._import_now():
            return left, None
        first = rows.search(lately, order="changed_at", limit=1).changed_at
        return left, minutes_left(left, done, fields.Datetime.now() - first)

    def _mine_domain(self) -> list:
        """The files of Odoo that go over this connection."""
        domain = self.env["ir.attachment"]._ocost_domain()
        if len(self._running()) > 1:
            domain.append(("company_id", "=", self.company_id.id))
        return domain

    def _compute_files(self):
        File = self.env["ocost.file"].sudo()  # counts, for administrators only
        Attachment = self.env["ir.attachment"].sudo()
        for connection in self:
            mine = [("connection_id", "=", connection.id)]
            connection.files_there = File.search_count(
                [*mine, ("ocost_id", "!=", False), ("withdrawn", "=", False)]
            )
            connection.files_waiting = File.search_count(
                [*mine, ("state", "in", ("todo", "reading"))]
            )
            connection.files_total = max(
                Attachment.search_count(connection._mine_domain()),
                connection.files_there,
            )

    # What is new in Ocost: every minute

    @api.model
    def _cron_fetch(self):
        for connection in self.search([("state", "in", ("on", "asking"))]):
            connection = connection._speaking()
            if connection.state == "asking":
                connection.poll()
            elif (
                not connection.retry_at or connection.retry_at <= fields.Datetime.now()
            ):
                connection._alone(connection._fetch)
                connection._alone(connection._bring_listed)
            self.env["ir.cron"]._commit_progress(1)
        self.env["ocost.file"]._bring_all()

    def _alone(self, work):
        """Two jobs met on one line: this one lets go. Its cursor wasn't kept
        either, so what it read is read again the next minute."""
        try:
            return work()
        except (TransactionRollbackError, IntegrityError) as e:
            self.env.cr.rollback()
            _logger.info("Ocost: two jobs met, one goes on later (%s)", e.pgcode)
            return False

    def _fetch(self) -> bool:
        """Reads the feed to its end; the cursor is kept with what it told."""
        self.ensure_one()
        try:
            client = self._client()
            while True:
                page = client.events(self.cursor or None)
                for event in page.get("events", []):
                    self._heard(event)
                self.cursor = page.get("cursor") or self.cursor
                self.looked_at = fields.Datetime.now()
                self._worked()
                self.env["ir.cron"]._commit_progress()
                if not page.get("more"):
                    return True
        except OcostError as e:
            if e.urn == GONE:
                # Away for longer than Ocost keeps the feed: compare instead.
                self.write({"cursor": False, "compared_at": False, "list_until": False})
                self.env.ref("ocost.cron_compare").sudo()._trigger()
            else:
                self._failed(e)
            return False

    def _heard(self, event: Json) -> None:
        """One event that can't be followed holds up no other: the nightly
        listing says again where its file is."""
        try:
            with self.env.cr.savepoint():
                self._event(event)
        except (OcostError, OperationalError):
            raise
        except Exception:
            _logger.exception("Ocost: event %s couldn't be followed", event.get("id"))

    def _event(self, event: Json) -> None:
        file, kind = event.get("file") or {}, event.get("type")
        rows = self.env["ocost.file"].search(
            [("connection_id", "=", self.id), ("ocost_id", "=", file.get("id"))]
        )
        if kind == "folder.changed":
            for folder in event.get("folders") or []:
                self.env["ocost.folder"].search(
                    [
                        ("connection_id", "=", self.id),
                        ("ocost_id", "=", folder["id"]),
                    ]
                )._given(folder["name"])
        elif kind == "file.created" and not rows:
            rows._announced(self, file)
        elif kind in ("file.created", "file.moved", "file.renamed", "file.changed"):
            rows._changed_there(self, file)
        elif kind in ("file.read", "file.not_read", "file.failed"):
            back = rows.filtered(lambda r: r.forgotten or r.deletion_waits)
            back._back()
            back.exists()._again()
            rows = rows.exists()
            # One with a change of Odoo's to tell learns by telling it.
            rows.filtered(lambda r: r.state != "todo")._learn(file)
            rows._closed_there(file)
        elif kind == "file.deleted":
            rows._forgotten()
            return
        if "expense" in file:
            rows = rows.search(  # one just announced has its line only now
                [("connection_id", "=", self.id), ("ocost_id", "=", file.get("id"))]
            )
            rows._marked(file, changed=kind == "expense.changed")

    def _was_before(self, at: str | None) -> bool:
        """Whether a file came into Ocost before the two were connected."""
        when = isoparse(at) if at else None  # Python 3.10 reads no "Z" itself
        if when and when.tzinfo:
            when = when.astimezone(pytz.utc).replace(tzinfo=None)
        return bool(when and self.connected_at and when < self.connected_at)

    # What is there already, and the nightly comparison: between the new ones

    @api.model
    def _cron_compare(self):
        """Every night: new models listed, both sides compared again."""
        self.env["ocost.scope"]._refresh()
        for connection in self.search([("state", "=", "on")]):
            connection = connection._speaking()
            connection._alone(connection._fetch)
            connection.write(
                {"compare_next": 0, "compared_at": False, "import_done": False}
            )
            connection.import_next = 0
            self.env["ir.cron"]._commit_progress(1)
        self._wake()

    def _bring_listed(self):
        """Every file Ocost has, once, a page at a time: first what was there
        before connecting, which the feed doesn't tell; then, each night, what
        changed since. After Odoo's own were walked, so what both have is known."""
        self.ensure_one()
        if not self.import_done or (self.list_until and self._recent(self.list_until)):
            return
        try:
            client, started = self._client(), fields.Datetime.now()
            since = None
            if self.list_until:
                since = (self.list_until - relativedelta(days=1)).isoformat() + "Z"
            while True:
                page = client.changed_files(since, self.list_cursor or None)
                for file in page.get("files", []):
                    closed = self.env["ocost.folder"]._says_closed(file)
                    if file.get("status") not in READ and not closed:
                        continue  # Nobody knows yet what it is, nor its folder.
                    file["content_hash"] = file.get("sha256")
                    rows = self.env["ocost.file"].search(
                        [
                            ("connection_id", "=", self.id),
                            ("ocost_id", "=", file["id"]),
                        ]
                    )
                    old = self._was_before(file.get("created_at"))
                    rows._announced(self, file, old)
                    self.env["ocost.file"].search(
                        [
                            ("connection_id", "=", self.id),
                            ("ocost_id", "=", file["id"]),
                        ]
                    )._marked(file)
                    # What moved while the feed was missed. One deleted here
                    # may be listed still: the law keeps it there.
                    rows.filtered(
                        lambda r: not (r.withdrawn or r.forgotten or r.deletion_waits)
                    )._changed_there(self, file)
                self.list_cursor = page.get("next_cursor")
                if not page.get("more") or not self.list_cursor:
                    self.write({"list_cursor": False, "list_until": started})
                    return
                self.env["ir.cron"]._commit_progress()
        except OcostError as e:
            self._failed(e)

    def _recent(self, at: datetime) -> bool:
        return at > fields.Datetime.now() - timedelta(hours=20)

    def _import_now(self) -> bool:
        """Whether files that were there before may go over now."""
        if self.import_paused:
            return False
        if not self.at_night:
            return True
        zone = pytz.timezone(self.company_id.partner_id.tz or self.env.user.tz or "UTC")
        hour = datetime.now(zone).hour
        return hour >= NIGHT[0] or hour < NIGHT[1]

    def _reading(self, attachment) -> Literal["full", "search"]:
        """What came since connecting in full, and the last months; what is
        older for the search alone."""
        connected = self.connected_at or fields.Datetime.now()
        since = connected - relativedelta(months=int(self.full_months))
        return "full" if attachment.create_date >= since else "search"

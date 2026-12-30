import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Collection
from datetime import timedelta
from typing import Literal

from dateutil.parser import isoparse

from odoo import api, fields, models
from odoo.api import SUPERUSER_ID
from odoo.exceptions import AccessError
from odoo.tools import SQL, format_amount, format_date

from ..client import BOOKS, KEPT, Client, Json, OcostError
from .scope import OWN

_logger = logging.getLogger(__name__)

HASHES = 500  # Asked for at once.
RECORDS = 20  # The most Ocost keeps with a file, per connection.
# Deleted in Ocost within an hour: this many are always followed, and more
# while they are at most this part of what the connection holds.
AT_ONCE, PART = 50, 10
LEASE = timedelta(minutes=6)  # Longer than the longest upload may take.
URGENT, OLD = 0, 10
# The expenses of a file, and why Ocost says nothing of them.
Spent = tuple[list[Json], str]
READ = ("read", "searchable")


class OcostOutbox(models.Model):
    """What changed, noted in the transaction that changed it.

    Only ever added to by people's transactions: they wait for nobody here,
    and never meet the job that sends, which empties it.
    """

    _name = "ocost.outbox"
    _description = "Files that changed"
    _log_access = False

    attachment = fields.Integer()
    folder = fields.Integer(help="A folder: the job looks what lies in it.")

    @api.model
    def _note(self, ids: Collection[int], model: str | None = None) -> None:
        """Notes files (or, with a model, its records) once, at the commit."""
        if not ids:
            return
        precommit = self.env.cr.precommit
        noted = precommit.data.get("ocost")
        if noted is None:
            noted = precommit.data["ocost"] = {}
            precommit.add(self.sudo()._write_down)  # sudo: anyone's change counts
        noted.setdefault(model, set()).update(ids)

    @api.model
    def _note_records(self, model: str, ids: Collection[int]) -> None:
        self._note(ids, model)

    @api.model
    def _note_folders(self, ids: Collection[int]) -> None:
        """A folder moved or renamed: noted as itself, however full it is."""
        self._note(ids, "folder")

    @api.model
    def _inside(self, folders: list[int]) -> list[int]:
        """The attachments in these folders; the app that has them knows."""
        return []

    def _write_down(self) -> None:
        cr = self.env.cr
        # Waking the job is most of what this costs. Where changes wait it is
        # awake; one that slips past its last look waits for its next minute.
        cr.execute("SELECT 1 FROM ocost_outbox LIMIT 1")
        awake = bool(cr.rowcount)
        for model, ids in cr.precommit.data.pop("ocost", {}).items():
            if model is None:
                cr.execute(
                    "INSERT INTO ocost_outbox (attachment) SELECT unnest(%s)",
                    [list(ids)],
                )
            elif model == "folder":
                cr.execute(
                    "INSERT INTO ocost_outbox (folder) SELECT unnest(%s)", [list(ids)]
                )
            else:
                cr.execute(
                    """INSERT INTO ocost_outbox (attachment)
                       SELECT id FROM ir_attachment
                        WHERE res_model = %s AND res_id = ANY(%s)
                          AND res_field IS NULL AND type = 'binary'""",
                    [model, list(ids)],
                )
            if cr.rowcount and not awake:
                self.env["ocost.connection"]._wake()
                awake = True


class OcostFile(models.Model):
    """One file of Odoo and what Ocost knows of it: what is still to do for
    it, and the line "In sync" shows. The latest state wins: whatever changed
    how often, the job compares Odoo now with what it last told Ocost."""

    _name = "ocost.file"
    _description = "File in Ocost"
    _order = "changed_at desc, id desc"

    connection_id = fields.Many2one(
        "ocost.connection", required=True, ondelete="cascade", index=True
    )
    company_id = fields.Many2one(related="connection_id.company_id", store=True)
    # No foreign key: deleting an attachment must neither wait for the job nor
    # lose the line that tells Ocost.
    attachment = fields.Integer(index=True, readonly=True)
    ocost_id = fields.Char(index=True, readonly=True)
    sha1 = fields.Char(readonly=True)
    sha256 = fields.Char(index=True, readonly=True)

    name = fields.Char()
    direction = fields.Selection(
        [("out", "Odoo → Ocost"), ("in", "Ocost → Odoo")], required=True, default="out"
    )
    state = fields.Selection(
        [
            ("todo", "Waiting"),
            ("reading", "Being read"),
            ("done", "Done"),
            ("filed", "Filed"),
            ("unread", "Not read"),
            ("held", "Not taken"),
            ("gone", "Removed"),
        ],
        required=True,
        default="todo",
        index=True,
    )
    reason = fields.Char(readonly=True)
    over_plan = fields.Boolean(
        index="btree_not_null", help="Waits for the plan's next month."
    )
    kind = fields.Char(readonly=True)
    res_model = fields.Char(readonly=True)
    res_id = fields.Many2oneReference(model_field="res_model", readonly=True)
    record_name = fields.Char(string="Where", readonly=True)
    changed_at = fields.Datetime(default=fields.Datetime.now, index=True)

    aside = fields.Boolean(help="From Ocost, and no record fits it for sure.")
    confidential = fields.Selection(
        [("told", "To look at"), ("seen", "Seen")],
        help="Confidential in Ocost, and not in a closed folder here.",
    )
    old = fields.Boolean(help="In Ocost before the two were connected, or made there.")
    folder_id = fields.Many2one(
        "ocost.folder", index="btree_not_null", ondelete="set null"
    )
    put_in_id = fields.Many2one(
        "ocost.folder", ondelete="set null", help="Where Ocost last had it."
    )
    reading = fields.Selection([("full", "In full"), ("search", "For the search")])
    priority = fields.Integer(default=URGENT)
    next_try = fields.Datetime(default=fields.Datetime.now)
    tries = fields.Integer()
    told = fields.Char(help="A digest of the records Ocost was last told.")
    withdrawn = fields.Boolean(help="Taken out of Ocost: gone in Odoo.")
    deletion_waits = fields.Boolean(
        index="btree_not_null", help="One of many deleted in Ocost at once."
    )
    put_away_at = fields.Datetime()
    put_away = fields.Boolean(help="Deleted in Ocost, out of sight here.")
    forgotten = fields.Boolean(help="Deleted in Ocost: stays in Odoo, not sent again.")
    expense = fields.Selection(
        [("asked", "Asked whose it is"), ("yes", "Somebody's expense")],
        readonly=True,
        help="Paid by one of the business's people with their own money: never a "
        "bill, whose supplier would be paid twice.",
    )
    expense_due = fields.Boolean(help="Ocost said something new of the expense.")
    expense_note = fields.Char(readonly=True, help="Why it is no expense here.")
    expense_said = fields.Char(help="A digest of what its record was last told of it.")
    made = fields.Char(help="The record made of this file, as it was left (`_stamp`).")

    def init(self):
        self.env.cr.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ocost_file__attachment_uniq
                ON ocost_file (attachment);
            CREATE UNIQUE INDEX IF NOT EXISTS ocost_file__in_uniq
                ON ocost_file (connection_id, ocost_id) WHERE direction = 'in';
            CREATE INDEX IF NOT EXISTS ocost_file__todo_idx
                ON ocost_file (priority, id) WHERE state = 'todo';
            """
        )

    def write(self, vals):
        """An administrator renames a file or moves it to another folder. The
        jobs are the superuser and write what they learned."""
        res = super().write(vals)
        if not self.env.su:
            for row in self.sudo():  # the write above checked the rights
                if "name" in vals and row.attachment:
                    self.env["ir.attachment"].browse(row.attachment).name = row.name
            self.sudo()._again()
        return res

    def _again(self):
        """Compared with Ocost once more, soon."""
        rows = self.filtered("attachment")
        rows.write(
            {
                "state": "todo",
                "tries": 0,
                "priority": URGENT,
                "next_try": fields.Datetime.now(),
            }
        )
        if rows:
            rows.connection_id[0]._wake()

    # The job

    @api.model
    def _cron_send(self):
        """Empties the outbox, then sends one file at a time, the new ones
        first; what was there before goes in between. Each file is committed
        alone, so a crash loses at most the answer to one, asked again."""
        cron = self.env["ir.cron"]
        started = time.monotonic()
        while True:
            self._empty_outbox()
            row = self._claim()
            if row:
                row._send()
            elif not self._step_back():
                return
            left = cron._commit_progress(1, remaining=self._open())
            if left <= 0 or time.monotonic() - started > 600:
                return

    def _ready(self):
        """Connections that may be asked now, and those of them whose old
        files may go."""
        ready = self.env["ocost.connection"].search(
            [
                ("state", "=", "on"),
                "|",
                ("retry_at", "=", False),
                ("retry_at", "<=", fields.Datetime.now()),
            ]
        )
        return ready, ready.filtered(lambda c: c._import_now())

    def _open_domain(self):
        ready, old = self._ready()
        return [
            ("state", "=", "todo"),
            ("attachment", "!=", False),
            ("next_try", "<=", fields.Datetime.now()),
            ("connection_id", "in", ready.ids),
            "|",
            ("priority", "<", OLD),
            ("connection_id", "in", old.ids),
        ]

    def _open(self):
        ready, old = self._ready()
        walking = old.filtered(lambda c: not c.import_done) or ready.filtered(
            lambda c: not c.compared_at
        )
        return self.search_count(self._open_domain()) + bool(walking)

    @api.model
    def _empty_outbox(self):
        cr = self.env.cr
        cr.execute(
            """DELETE FROM ocost_outbox WHERE id IN (
                 SELECT id FROM ocost_outbox ORDER BY id LIMIT 1000
                    FOR UPDATE SKIP LOCKED) RETURNING attachment, folder"""
        )
        noted = cr.fetchall()
        ids = {attachment for attachment, _folder in noted if attachment}
        folders = [folder for _attachment, folder in noted if folder]
        ids = sorted(ids.union(self.env["ocost.outbox"]._inside(folders)))
        if not ids:
            return
        now = fields.Datetime.now()
        rows = self.search([("attachment", "in", ids)])
        rows.write({"state": "todo", "next_try": now, "tries": 0, "priority": URGENT})
        attachments = self.env["ir.attachment"].browse(
            set(ids) - set(rows.mapped("attachment"))
        )
        attachments = attachments.exists().filtered_domain(attachments._ocost_domain())
        self._add(attachments, URGENT)

    def _add(self, attachments, priority):
        vals = []
        for attachment in attachments:
            connection = attachment._ocost_connection()
            if connection:
                vals.append(
                    {
                        "connection_id": connection.id,
                        "attachment": attachment.id,
                        "name": attachment.name,
                        "priority": priority,
                        "reading": connection._reading(attachment),
                    }
                )
        return self.create(vals)

    def _claim(self, domain=None):
        """The next file, held for `LEASE` and committed: a worker that dies
        leaves it to the next one, and no lock is held while Ocost answers."""
        query = self._search(
            domain or self._open_domain(), order="priority, id", limit=1
        )
        found = self.env.execute_query(SQL("%s FOR UPDATE SKIP LOCKED", query.select()))
        row = self.browse(found[0] if found else ())
        row = row.with_env(row.connection_id._speaking().env)
        if row:
            row.next_try = fields.Datetime.now() + LEASE
            self.env["ir.cron"]._commit_progress()
        return row

    def _attempt(self, work: Callable[[], None]) -> bool:
        """Runs one file's work; whatever happens, the next one comes. Whether
        it went through."""
        self.ensure_one()
        connection = self.connection_id
        try:
            with self.env.cr.savepoint():
                work()
            connection._worked()
            return True
        except OcostError as e:
            # Kept: out of our sight, or deleted there a moment ago, which the
            # feed says within a minute or two.
            soon = e.urn == KEPT and self.tries < 2
            if e.kind == "refused" and not soon:
                self._set("held", connection._words(e))
                return False
            if e.kind in ("waits", "refused"):
                self._later(True)
                return False
            connection._failed(e)
            self._later(e.kind == "server")
        except Exception:
            _logger.exception("Ocost: file %s couldn't be synced", self.id)
            self._later(True)
            self.reason = self.env._("Something went wrong in Odoo. It is tried again.")
        return False

    def _later(self, its_fault: bool) -> None:
        """Tried again: at once when only the network was away, else longer
        each time."""
        wait = 0
        if its_fault:
            self.tries += 1
            wait = min(60 * 2 ** min(self.tries, 9), 6 * 3600)
        self.next_try = fields.Datetime.now() + timedelta(seconds=wait)

    def _set(self, state: str, reason: str | bool = False, **vals) -> None:
        if state in ("done", "filed"):
            reason = reason or self[:1].expense_note
        self.write(
            {
                "state": state,
                "reason": reason,
                "tries": 0,
                "changed_at": fields.Datetime.now(),
                **vals,
            }
        )

    # One file from Odoo

    def _send(self):
        spent: list[Spent] = []
        if self.expense_due and self.expense == "yes" and self.ocost_id:
            if not self._attempt(lambda: spent.append(self._spent())):
                return
            # Ocost may take its time to answer. What a person did here in the
            # meantime counts: from now on Odoo is looked at anew.
            self.env["ir.cron"]._commit_progress()
            self.env.invalidate_all()
        self._attempt(lambda: self._reconcile(*spent))

    def _reconcile(self, spent: Spent | None = None):
        """Makes Ocost hold what Odoo has now, whatever happened since."""
        attachment = self.env["ir.attachment"].browse(self.attachment).exists()
        wanted = attachment._ocost_connection() if attachment else None
        if not wanted:
            if self._bill_went():
                # The bill of what somebody paid themselves, or of an invoice
                # that lay in a folder before: rightly deleted, and now there
                # is room for the expense, or it lies there again. Documents
                # may have put the file into its trash.
                self.expense_due = bool(self.expense)
                self._fetch_again(self.folder_id or self.put_in_id)
                return
            record = attachment and attachment._ocost_parent()
            self._withdraw(gone=not record or not record._ocost_there())
            self._set("gone", withdrawn=not self._stands())
            return
        if wanted != self.connection_id:
            # Its record went to another company, and with it to its business.
            self._withdraw()
            self.write(
                {
                    "connection_id": wanted.id,
                    "ocost_id": False,
                    "told": False,
                    "direction": "out",
                    "forgotten": False,
                }
            )
        if attachment.checksum != self.sha1:
            sha256 = attachment._ocost_sha256()
            if self.sha256 and self.sha256 != sha256:
                self._withdraw()
                self.write({"ocost_id": False, "told": False, "forgotten": False})
            self.write({"sha1": attachment.checksum, "sha256": sha256})
        record = attachment._ocost_parent()
        if (self.res_model, self.res_id) != (record._name, record.id):
            self.aside = False  # Somebody put it where it belongs.
        self.write(
            {
                "name": attachment.name,
                "res_model": record._name,
                "res_id": record.id,
                "record_name": record.display_name,
            }
        )
        if self.deletion_waits:
            # Telling Ocost anything of it would bring it back there.
            said = self.env._("Deleted in Ocost, waits for your answer.")
            self._set("done", said)
            return
        if self.forgotten:
            self._set("done", self.env._("Not in Ocost any more, kept in Odoo."))
            return
        if self.expense_due and self.ocost_id:
            self._put_expense(spent)
            attachment = self.env["ir.attachment"].browse(self.attachment).exists()
            if not attachment:
                return  # On its way again, a bill after all.
        self._tell(attachment)

    def _alike(self):
        """The other living lines of the same bytes in this connection."""
        return self.search(
            [
                ("connection_id", "=", self.connection_id.id),
                ("sha256", "=", self.sha256),
                ("sha256", "!=", False),
                ("attachment", "!=", False),
                ("withdrawn", "=", False),
                ("id", "!=", self.id),
            ]
        )

    def _records(self, rows) -> list[Json]:
        records = {}
        for attachment in (
            self.env["ir.attachment"].browse(rows.mapped("attachment")).exists()
        ):
            if attachment._ocost_connection() == self.connection_id:
                record = attachment._ocost_parent()._ocost_record()
                records[record["ref"]] = record
        return [records[k] for k in sorted(records)][:RECORDS]

    def _folders(self, rows) -> list[Json]:
        """The folders the file lies in, the top one first."""
        for row in rows:
            path, folder = [], row.folder_id
            while folder and folder.kind != "root":
                step = {"ref": f"ocost.folder,{folder.id}", "name": folder.name}
                path.insert(0, {**step, "id": folder._known_as()})
                folder = folder.parent_id
            if path:
                return path
        return []

    def _tell(self, attachment):
        client: Client = self.connection_id._client()
        alike = self._alike()
        records = self._records(self | alike)
        about = {"name": attachment.name, "folders": self._folders(self | alike)}
        digest = hashlib.sha256(
            json.dumps([records, about], sort_keys=True).encode()
        ).hexdigest()
        known = alike.filtered(lambda r: r.ocost_id and not r.forgotten)[:1]
        if (not self.ocost_id or self.withdrawn) and known:
            self.write({"ocost_id": known.ocost_id, "withdrawn": False, "told": False})
        if self.ocost_id and not self.withdrawn:
            if self.told != digest:
                try:
                    file = client.set_records(self.ocost_id, records, **about)
                except OcostError as e:
                    if e.status != 404:
                        raise
                    self._forgotten(for_good=True)
                    return
                if not file:
                    # In Ocost's Trash, and the feed hasn't said so yet.
                    raise OcostError("waits")
                self.told = digest
                if file.get("status"):
                    self._learn(file)
                    return
            if self.state == "todo":
                self._set("filed" if self.aside else "done")
            return
        file = client.send_file(
            attachment.name,
            attachment._ocost_bytes(),
            attachment.mimetype,
            records,
            about["folders"],
            self.reading or "full",
        )
        self.write({"ocost_id": file["id"], "told": digest, "withdrawn": False})
        # Bytes Ocost had already keep the records they had: set ours alone.
        kept = {r["ref"] for r in file.get("records", [])}
        if kept != {r["ref"] for r in records}:
            client.set_records(file["id"], records, **about)
        self._learn(file)

    def _withdraw(self, gone: bool = True) -> None:
        """Tells Ocost what is left of the file here. With nothing left, that
        it was deleted, which puts it into Ocost's Trash: only when it is
        `gone`, never because it isn't to be sent any more."""
        if not self.ocost_id or self.withdrawn or self.forgotten:
            return
        left = self._alike()
        records = self._records(left)
        about = {"folders": self._folders(left)}
        if gone and not left:
            about = {"deleted": True}
        client: Client = self.connection_id._client()
        try:
            client.set_records(self.ocost_id, records, **about)
        except OcostError as e:
            if e.status != 404:
                raise

    def _learn(self, file: Json) -> None:
        """What Ocost says of the file, on each line of it."""
        status = file.get("status")
        documents = file.get("documents") or []
        kind = file.get("kind") or (documents[0].get("kind") if documents else False)
        for row in self:
            if row.withdrawn or row.forgotten:
                continue
            state, reason = "reading", False
            over = status == "not_read" and file.get("reason") == "limit"
            if status in READ:
                state = "filed" if row.aside else "done"
            elif status in ("not_read", "failed", "needs_company"):
                state, reason = "unread", self.env._("Ocost couldn't read it.")
            if over:
                day = row._read_from(file)
                reason = self.env._("Waits for your plan's next month.")
                if day:
                    reason = self.env._("Your plan is used up. Read from %s.", day)
            if (row.state, row.kind or False) != (state, kind or row.kind or False):
                row._set(state, reason, kind=kind or row.kind)
            if row.over_plan != over:
                row.over_plan = over

    def _read_from(self, file: Json) -> str | Literal[False]:
        """The day Ocost reads on, which it says with the file; an event of
        the feed doesn't, so what it last said of the plan has to do."""
        connection = self.connection_id
        if file.get("renews_on"):
            connection.plan_renews = file["renews_on"]
        elif not connection.plan_renews or connection.plan_renews < fields.Date.today():
            connection._plan(prepare=False)
        return connection.plan_renews and format_date(self.env, connection.plan_renews)

    def _forgotten(self, for_good: bool = False, sure: bool = False) -> None:
        """Deleted in Ocost: put away here too where Odoo can put a file away.
        On a record it can't: there it stays, and Ocost is told so and takes
        its own back, unless it is gone there `for_good`. Many at once wait
        until an administrator is `sure`."""
        for row in self:
            if not row.attachment:
                row.unlink()  # Never arrived here: nothing to keep.
            elif row.withdrawn or row.forgotten or (row.deletion_waits and not sure):
                continue
            elif for_good:
                # Or only out of this connection's sight: nothing is put away.
                said = self.env._("Not in Ocost any more, kept in Odoo.")
                row._set("done", said, forgotten=True)
            elif row._on_record():
                row.told = False
                row._again()
            elif not sure and row._too_many():
                said = self.env._("Deleted in Ocost, waits for your answer.")
                row._set("done", said, deletion_waits=True)
            elif row._put_away():
                said = self.env._("Deleted in Ocost, put away here.")
                row._set(
                    "done",
                    said,
                    forgotten=True,
                    put_away=True,
                    put_away_at=fields.Datetime.now(),
                    deletion_waits=False,
                )

    def _too_many(self) -> bool:
        """Whether one more deletion is past what anybody does by hand: a slip
        in Ocost, or somebody who shouldn't be there."""
        mine = [("connection_id", "=", self.connection_id.id)]
        since = fields.Datetime.now() - timedelta(hours=1)
        since = max(since, self.connection_id.answered_at or since)
        lately = self.search_count([*mine, ("put_away_at", ">", since)])
        if lately < AT_ONCE:
            return False
        held = [("ocost_id", "!=", False), ("withdrawn", "=", False)]
        held += [("forgotten", "=", False)]
        return (lately + 1) * PART > self.search_count([*mine, *held]) + lately

    def _put_away(self) -> bool:
        """In the addon's own list: out of sight for all but administrators."""
        return self.res_model == OWN

    def _back(self) -> None:
        """Restored in Ocost: back here too, fetched again if it is gone."""
        attachments = self.env["ir.attachment"].browse([r.attachment for r in self])
        there = set(attachments.exists().ids)
        gone = self.filtered(lambda r: r.attachment not in there)
        # The same bytes may have hung in several places: one file comes back.
        fetched = self.browse() if gone < self else gone[:1]
        (gone - fetched).unlink()
        for row in self - (gone - fetched):
            row.write(
                {
                    "forgotten": False,
                    "put_away": False,
                    "put_away_at": False,
                    "deletion_waits": False,
                    "withdrawn": False,
                    "told": False,
                }
            )
            if row not in gone:
                row._set("filed" if row.aside else "done")
            else:
                row.write(
                    {
                        "direction": "in",
                        "attachment": False,
                        "state": "todo",
                        "next_try": fields.Datetime.now(),
                    }
                )

    def _changed_there(self, connection, file: Json) -> None:
        """Moved, renamed or restored in Ocost. What a person changed in Odoo
        since stands, and is what Ocost is told next."""
        Folder = self.env["ocost.folder"]
        # Any word of a file that was dropped means it is back.
        self.filtered(lambda r: r.forgotten or r.withdrawn or r.deletion_waits)._back()
        self = self.exists()
        for row in self:
            attachment = self.env["ir.attachment"].browse(row.attachment).exists()
            name = file.get("name")
            # Ocost writes a name on one line and without slashes: no new name.
            renamed = name and name != re.sub(r"[/\\]", "-", " ".join(row.name.split()))
            if attachment and renamed and attachment.name == row.name:
                attachment.name = row.name = name
            if row.direction == "in" and ("folders" in file or "project" in file):
                folder, former = Folder._of(connection, file), row.put_in_id
                if folder != former:
                    row.put_in_id = folder
                    # Confidential from now on: into its closed folder, also
                    # from where a person had put it.
                    pulled = folder._is_closed() and not row._on_record()
                    if not attachment:
                        row.folder_id = folder
                    elif row._read_at_last(former, folder):
                        row._fetch_again(folder)
                    elif pulled or row._lies_in(former):
                        row._move(folder)
        self._closed_there(file)
        self._again()

    def _read_at_last(self, former, folder) -> bool:
        """Stored unread, as nobody knew what it was, or past the plan, and
        read by now: only now it can become a bill or go on its order."""
        waited = former.kind == "unread" and not folder._is_closed()
        return waited and not (self.old or self._on_record()) and self._lies_in(former)

    def _fetch_again(self, folder) -> None:
        """As if it arrived now; what was stored unread makes room for it."""
        attachment = self.env["ir.attachment"].browse(self.attachment)
        self.write(
            {
                "attachment": False,
                "folder_id": folder.id,
                "aside": False,
                "state": "todo",
                "next_try": fields.Datetime.now(),
            }
        )
        self._drop(attachment)

    def _drop(self, attachment) -> None:
        attachment.exists().unlink()

    def _closed_there(self, file: Json) -> None:
        """Confidential in Ocost, and where Odoo's own rights decide: on a
        record, or uploaded here. It stays; an administrator is told once."""
        if "folders" not in file:
            return
        closed = self.env["ocost.folder"]._says_closed(file)
        for row in self.filtered(lambda r: bool(r.attachment and not r.withdrawn)):
            if not closed or row._lies_closed():
                row.confidential = False
            elif not row.confidential:
                row.confidential = "told"

    def _on_record(self) -> bool:
        """Whether it hangs on a record of an app, not in a folder alone."""
        attachment = self.env["ir.attachment"].browse(self.attachment).exists()
        return bool(attachment) and attachment.res_model != OWN

    def _lies_in(self, folder) -> bool:
        return self.folder_id == folder

    def _lies_closed(self) -> bool:
        return not self._on_record() and self.folder_id._is_closed()

    def action_seen(self):
        """An administrator has seen that a confidential file lies open."""
        self.check_access("write")
        self.sudo().confidential = "seen"  # no change of the file: nothing to tell

    def _move(self, folder):
        self.folder_id = folder

    # One file from Ocost

    def _announced(self, connection, file: Json, old: bool = False) -> None:
        """A file that is new in Ocost: a line to fetch it by, once. `self`
        are the lines that have it already."""
        if self or not file.get("id"):
            return
        alike = self.search(
            [
                ("connection_id", "=", connection.id),
                ("sha256", "=", file.get("content_hash") or "-"),
                ("withdrawn", "=", False),
            ]
        )
        if alike:
            alike.filtered(lambda r: not r.forgotten).write({"ocost_id": file["id"]})
            return
        folder = self.env["ocost.folder"]._of(connection, file)
        self.create(
            {
                "connection_id": connection.id,
                "direction": "in",
                "ocost_id": file["id"],
                "sha256": file.get("content_hash"),
                "name": file.get("name"),
                "kind": file.get("kind"),
                "folder_id": folder.id,
                "put_in_id": folder.id,
                # Of what Ocost made, only our own invoices say what they are.
                "old": old or bool(file.get("made_in_ocost") and not file.get("kind")),
            }
        )

    @api.model
    def _bring_all(self):
        cron = self.env["ir.cron"]
        while row := self._claim(
            [
                ("state", "=", "todo"),
                ("direction", "=", "in"),
                ("attachment", "=", False),
                ("next_try", "<=", fields.Datetime.now()),
                ("connection_id", "in", self._ready()[0].ids),
            ]
        ):
            row._attempt(row._bring)
            if cron._commit_progress(1) <= 0:
                return

    def _bring(self):
        """Fetches a file and puts it where it belongs, all or nothing."""
        connection = self.connection_id
        # What was in Ocost before connecting was booked long ago, and what
        # Ocost made itself is no supplier's: no bills of them. People's papers
        # and private contracts go on no record either.
        alone = self.old or self.folder_id._is_closed()
        # Somebody's expense, or asked whether it is one: put right once it is
        # here (`_put_expense`), and never a bill meanwhile.
        alone = alone or bool(self.expense)
        client, ocost_id = connection._client(), self.ocost_id
        fetched = self._fetched(client, ocost_id, alone) if ocost_id else None
        if not fetched:
            self.unlink()
            return
        document, content = fetched
        sha256 = hashlib.sha256(content).hexdigest()
        if self.sha256 and self.sha256 != sha256:
            raise OcostError("server")
        # The same bytes may hang in Odoo already, not sent yet.
        attachment = self._here(content)
        place = self._as_odoo()
        if not attachment:
            if alone:
                attachment = place._place_in_folder(content)
            else:
                attachment = place._place(document, content)
        row = self.search([("attachment", "=", attachment.id)])
        if row:  # On its way out as this came in: one line is enough.
            row.write({"ocost_id": self.ocost_id, "sha256": sha256})
            row._marked({"expense": self.expense or None})
            self.unlink()
            return
        if not self.aside:
            place._also_in_folder(attachment)
        self._hangs(attachment)
        self.write(
            {
                "sha256": sha256,
                "kind": document.get("kind") or self.kind,
                "priority": URGENT,
                "next_try": fields.Datetime.now(),
            }
        )
        # Still to do: tell Ocost where it went (`_tell`).
        connection._wake()

    def _as_odoo(self):
        """As Odoo itself (the job's user), in the company of the connection."""
        company = self.connection_id.company_id
        return self.with_company(company).with_context(
            allowed_company_ids=company.ids, tracking_disable=False
        )

    def _hangs(self, attachment) -> None:
        """Where the file is now."""
        record = attachment._ocost_parent()
        self.write(
            {
                "attachment": attachment.id,
                "sha1": attachment.checksum,
                "res_model": record._name,
                "res_id": record.id,
                "record_name": record.display_name,
            }
        )

    def _fetched(
        self, client: Client, ocost_id: str, alone: bool
    ) -> tuple[Json, bytes] | None:
        """What the file says, unless it is only to be stored, and its bytes;
        nothing when it is gone from Ocost meanwhile."""
        document: Json = {}
        if not alone:
            try:
                document = client.document(ocost_id)
            except OcostError as e:
                # Marked, without a document, or still read: the file has to do.
                if e.status not in (403, 404, 409):
                    raise
        try:
            return document, client.content(ocost_id)
        except OcostError as e:
            if e.status == 404:
                return None
            raise

    def _here(self, content: bytes):
        Attachment = self.env["ir.attachment"]
        # Odoo's own checksum of a file, no secret.
        sha1 = hashlib.sha1(content, usedforsecurity=False).hexdigest()
        found = Attachment.search(
            [
                *Attachment._ocost_domain(),
                ("checksum", "=", sha1),
                ("file_size", "=", len(content)),
            ]
        )
        for attachment in found:
            if attachment._ocost_connection() == self.connection_id:
                return attachment
        return Attachment

    def _attach(self, record, content: bytes):
        """The file on a record, as any upload would be."""
        return self.env["ir.attachment"].create(
            {
                "name": self.name or self.env._("Document"),
                "raw": content,
                "res_model": record._name,
                "res_id": record.id,
                "company_id": self.company_id.id,
            }
        )

    def _place(self, document: Json, content: bytes):
        """Where a file from Ocost goes, never guessed: on the one record it
        names by an exact number, else into the list "From Ocost". The apps'
        own modules know more places."""
        record = self._named(document)
        if record:
            return self._attach(record, content)
        return self._place_in_folder(content)

    def _place_in_folder(self, content: bytes):
        self.aside = True
        return self._attach(self, content)

    def _also_in_folder(self, attachment):
        """A project's file on a record lies in the project's folder as well,
        one file and not two. Here its line says so."""
        if self.folder_id.kind == "root":
            self.folder_id = False

    def _to_move(self) -> bool:
        """Whether it lies where Ocost put it, in a folder and on no record."""
        return (
            self.direction == "in"
            and not self._on_record()
            and self._lies_in(self.put_in_id)
        )

    def _now_with(self, attachment) -> None:
        former = self.env["ir.attachment"].browse(self.attachment)
        self.aside = False
        self._hangs(attachment)
        self._drop(former)
        self._also_in_folder(attachment)

    def _named(self, document: Json, models_: tuple[str, ...] = ()):
        """The one record of this company the document names (`belongs_to`),
        among these models first; none when it names several."""
        found = []
        for one in document.get("belongs_to") or []:
            ref = (one.get("record") or {}).get("ref") or ""
            name, _sep, number = ref.partition(",")
            if name in self.env["ocost.scope"]._enabled() and number.isdigit():
                record = self.env[name].browse(int(number)).exists()
                if record and self._fits(record):
                    found.append(record)
        for name in models_:
            of_model = [r for r in found if r._name == name]
            if of_model:
                return of_model[0] if len(of_model) == 1 else None
        return found[0] if len(found) == 1 else None

    def _fits(self, record) -> bool:
        company = "company_id" in record._fields and record.company_id
        return not company or company == self.connection_id.company_id

    # What somebody paid with their own money

    def _marked(self, file: Json, changed: bool = False) -> None:
        """Whether it is somebody's expense, as Ocost says now. One that says
        nothing of it is older than that, and all stays as it was."""
        if "expense" not in file:
            return
        # A mark of a later Ocost is no bill either, whatever it means.
        mark = file["expense"] and ("yes" if file["expense"] == "yes" else "asked")
        for row in self:
            if changed or (row.expense or None) != mark:
                row.write({"expense": mark, "expense_due": True})
                row._again()

    def _expense_open(self) -> bool:
        """Whether to ask again at night what a missed event would have said."""
        return False

    def _stands(self) -> bool:
        """Whether something made of the file is still told of without it."""
        return False

    def _bill_went(self) -> bool:
        """Whether it hung on a bill that was deleted, and is an expense, or
        was here before there was a bill."""
        if not (self.expense or self.old) or self.direction != "in":
            return False
        if self.res_model != "account.move" or self.res_model not in self.env:
            return False
        return not self.env[self.res_model].browse(self.res_id).exists()

    def _spent(self) -> Spent:
        """What Ocost says of the expenses in this file."""
        try:
            return self.connection_id._client().expenses(self.ocost_id), ""
        except OcostError as e:
            if e.status != 403:
                raise
            if e.urn == BOOKS:
                return [], self.env._(
                    "Somebody's expense. Ocost keeps your books and pays it back."
                )
            return [], self.env._("Somebody's expense. Ocost doesn't say whose.")

    def _put_expense(self, spent: Spent | None) -> None:
        """Makes Odoo say of the file what Ocost does: whose expense it is, that
        this is still asked, or neither, and then it may be a bill after all."""
        if self.expense == "yes" and spent is None:
            raise OcostError("waits")  # Marked just now: asked the next time.
        found, why = spent or ([], "")
        self.expense_due = False
        attachment = self.env["ir.attachment"].browse(self.attachment)
        before = self.connection_id.connected_at
        if self.old or (before and attachment.create_date < before):
            # Booked long ago, as all from before the two were connected; but a
            # bill that is still a draft says it is not to be paid.
            record = attachment._ocost_parent()
            if record._name != "account.move" or record.state != "draft":
                return
        place = self._as_odoo()
        if self.expense:
            place._take_back()  # Whoever it is, the supplier has the money.
        if why:
            self.expense_note = why
            return
        self.expense_note = place._expenses(found)
        if self.expense or not (self.direction == "in" and self.aside):
            return
        if self._lies_in(self.put_in_id) and not self.folder_id._is_closed():
            self._fetch_again(self.folder_id)

    def _take_back(self) -> None:
        """The draft an app's module made of this file before it was known to
        be an expense, only as long as nobody touched it."""

    def _expenses(self, found: list[Json]) -> str | Literal[False]:
        """What to do with the expenses of this file: without an app for them,
        whose it is said on the record it hangs on. Returns why there is none."""
        if self.expense == "asked":
            said = self._asked_words()
        else:
            said = " ".join(self._expense_words(e) for e in found)
        digest = hashlib.sha256(said.encode()).hexdigest() if said else False
        record = self.env["ir.attachment"].browse(self.attachment)._ocost_parent()
        chats = record is not None and "message_ids" in record._fields
        if digest != self.expense_said and chats:
            record.message_post(
                body=said or self.env._("Ocost says this is nobody's expense.")
            )
        self.expense_said = digest
        return said or False

    def _asked_words(self) -> str:
        return self.env._(
            "Ocost asks whether one of your people paid this with their own money. "
            "Nothing is to be paid until then."
        )

    def _expense_words(self, one: Json) -> str:
        """One expense in a sentence or three."""
        named = one.get("currency") or ""
        currency = self.env["res.currency"].with_context(active_test=False)
        currency = currency.search([("name", "=", named)], limit=1)

        def amount(value) -> str:
            if currency:
                return format_amount(self.env, value, currency)
            return f"{value} {named}".strip()

        gross, owed = one.get("gross"), one.get("owed")
        about = [one.get("supplier"), one.get("number")]
        about = ", ".join(x for x in [*about, gross and amount(gross)] if x)
        person = (one.get("person") or {}).get("name")
        said = [
            self.env._("Paid by %s with their own money, not a bill to pay.", person)
        ]
        if not person:
            said = [self._asked_words()]
        if about:
            said.append(f"{about}.")
        if gross and owed is not None and owed != gross:
            said.append(self.env._("Owed after credit notes: %s.", amount(owed)))
        project, centre = one.get("project") or {}, one.get("cost_center") or {}
        if project:
            said.append(self.env._("Project: %s.", project.get("name")))
        if centre:
            named = " ".join(x for x in (centre.get("code"), centre.get("name")) if x)
            said.append(self.env._("Cost centre: %s.", named))
        if one.get("state") == "approved":
            who, at = one.get("approved_by"), one.get("approved_at")
            day = format_date(self.env, isoparse(at).date()) if at else ""
            if who:
                said.append(
                    self.env._(
                        "Approved in Ocost by %(who)s, %(day)s.", who=who, day=day
                    )
                )
            else:
                said.append(self.env._("Approved in Ocost, %s.", day))
        elif one.get("state") == "waiting":
            said.append(self.env._("Not approved in Ocost yet."))
        return " ".join(said)

    def _back_in_folder(self) -> None:
        """The record it hangs on goes: the file stays, where files lie that
        came from Ocost."""
        former = self.env["ir.attachment"].browse(self.attachment)
        content = former._ocost_bytes()
        folder = self.folder_id or self.put_in_id
        self.folder_id = folder or self.folder_id._root(self.connection_id)
        self._hangs(self._as_odoo()._place_in_folder(content))
        self._drop(former)

    @api.model
    def _stamp(self, record) -> str:
        """Who wrote a record last and when: every change of a field moves it."""
        record.flush_recordset()
        record.invalidate_recordset(["write_uid", "write_date"])
        return f"{record.write_uid.id} {record.write_date}"

    def _untouched(self, record, stamp: str | Literal[False]) -> bool:
        """Whether a record is as Odoo itself left it: no field written since,
        nothing said on it, attached to it or planned for it by anybody."""
        odoo = self.env["res.users"].browse(SUPERUSER_ID).partner_id
        others = record.message_ids.filtered(
            lambda m: m.author_id != odoo or m.message_type == "comment"
        )
        files = self.env["ir.attachment"].search(
            [("res_model", "=", record._name), ("res_id", "=", record.id)]
        )
        return bool(
            stamp
            and self._stamp(record) == stamp
            and not others
            and any(f.checksum == self.sha1 for f in files)
            and all(f.create_uid.id == SUPERUSER_ID for f in files)
            and all(a.create_uid.id == SUPERUSER_ID for a in record.activity_ids)
        )

    # What was there before, and the nightly comparison

    @api.model
    def _scope_changed(self, names):
        """Models switched on or off: their files go over, or leave."""
        self = self.sudo()  # an administrator's switch, the job's lines
        rows = self.search([("res_model", "in", names), ("attachment", "!=", False)])
        rows.write(
            {"state": "todo", "next_try": fields.Datetime.now(), "priority": URGENT}
        )
        connections = self.env["ocost.connection"].sudo().search([("state", "=", "on")])
        connections.write({"import_next": 0, "import_done": False})
        if connections:
            connections[0]._wake()

    @api.model
    def _step_back(self) -> bool:
        """One batch of the files that were there before, or of the
        comparison; whether there was one."""
        ready, old = self._ready()
        for connection in ready.filtered(lambda c: not c.compared_at):
            self._attempt_on(connection._speaking(), self._compare)
            return True
        for connection in old.filtered(lambda c: not c.import_done):
            self._attempt_on(connection._speaking(), self._import)
            return True
        return False

    def _attempt_on(self, connection, work):
        try:
            with self.env.cr.savepoint():
                work(connection)
            connection._worked()
        except OcostError as e:
            connection._failed(e)
            if not connection.retry_at and connection.state == "on":
                connection.retry_at = fields.Datetime.now() + timedelta(minutes=1)

    def _import(self, connection):
        """The newest files that have no line yet, asked for by their hash
        first: what Ocost has isn't sent."""
        Attachment = self.env["ir.attachment"]
        domain = Attachment._ocost_domain()
        if connection.import_next:
            domain.append(("id", "<", connection.import_next))
        walked = Attachment.search(domain, order="id desc", limit=HASHES)
        if not walked:
            connection.write({"import_done": True})
            return
        lined = set(
            self.search([("attachment", "in", walked.ids)]).mapped("attachment")
        )
        rows = self._add(walked.filtered(lambda a: a.id not in lined), OLD)
        rows = rows.filtered(lambda r: r.connection_id == connection)
        for row in rows:
            attachment = Attachment.browse(row.attachment)
            row.write(
                {"sha1": attachment.checksum, "sha256": attachment._ocost_sha256()}
            )
            attachment.invalidate_recordset(["raw", "datas"])
        if rows:
            client: Client = connection._client()
            known = client.known(sorted({r.sha256 for r in rows if r.sha256}))
            for row in rows:
                if row.sha256 in known:
                    row.ocost_id = known[row.sha256]["id"]
        connection.import_next = walked[-1].id

    def _compare(self, connection):
        """The next lines against Ocost: what it lacks is sent again, what
        Odoo lacks leaves."""
        rows = self.search(
            [
                ("connection_id", "=", connection.id),
                ("id", ">", connection.compare_next),
                ("attachment", "!=", False),
                ("sha256", "!=", False),
                ("withdrawn", "=", False),
                ("forgotten", "=", False),
                ("deletion_waits", "=", False),
            ],
            order="id",
            limit=HASHES,
        )
        if not rows:
            connection.compared_at = fields.Datetime.now()
            return
        Attachment = self.env["ir.attachment"]
        attachments = Attachment.browse([r.attachment for r in rows]).exists()
        here = {a.id for a in attachments if a._ocost_connection() == connection}
        client: Client = connection._client()
        known = client.known(sorted({r.sha256 for r in rows if r.sha256}))
        again = {"state": "todo", "next_try": fields.Datetime.now()}
        for row in rows:
            if row.attachment not in here:
                row.write(again)
            elif row.sha256 not in known:
                # Deleted there, lost, or only out of our sight: told once more
                # what Odoo holds, Ocost says which. Never sent again unasked.
                if row.state != "held":
                    row.write({**again, "told": False})
            else:
                file = known[row.sha256]
                row._marked(file, changed=row._expense_open())
                if row.ocost_id != file["id"]:
                    row.write({**again, "ocost_id": file["id"], "told": False})
                elif row.state != "todo":
                    row._learn(file)
        connection.compare_next = rows[-1].id

    # The pages

    def action_again(self):
        """Sends a file again that Ocost deleted or didn't take: only ever by
        a person's press."""
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(self.env._("Only an administrator sends files again."))
        self.check_access("read")
        # sudo: the job's own lines, written by nobody else.
        self.sudo().write(
            {
                "state": "todo",
                "forgotten": False,
                "put_away": False,
                "ocost_id": False,
                "told": False,
                "tries": 0,
                "next_try": fields.Datetime.now(),
                "priority": URGENT,
            }
        )
        self.sudo().connection_id._wake()

    def action_open(self):
        """The record the file hangs on, else the file itself."""
        self.ensure_one()
        record = (
            self.env[self.res_model].browse(self.res_id).exists()
            if self.res_model and self.res_model in self.env and self.res_model != OWN
            else None
        )
        if record:
            return {
                "type": "ir.actions.act_window",
                "res_model": record._name,
                "res_id": record.id,
                "views": [(False, "form")],
            }
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self.attachment}",
            "target": "new",
        }

    @api.model
    def _statuses(self) -> dict[str, str]:
        """The states in words, for "In sync"."""
        return dict(self._fields["state"]._description_selection(self.env))

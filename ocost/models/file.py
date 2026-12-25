import hashlib
import json
import logging
import time
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import SQL

from ..client import OcostError
from .scope import OWN

_logger = logging.getLogger(__name__)

HASHES = 500  # Asked for at once.
RECORDS = 20  # The most Ocost keeps with a file, per connection.
LEASE = timedelta(minutes=6)  # Longer than the longest upload may take.
URGENT, OLD = 0, 10
READ = ("read", "searchable")


class OcostOutbox(models.Model):
    """What changed, noted in the transaction that changed it.

    Only ever added to by people's transactions: they wait for nobody here,
    and never meet the job that sends, which empties it.
    """

    _name = "ocost.outbox"
    _description = "Files that changed"
    _log_access = False

    attachment = fields.Integer(required=True)

    @api.model
    def _note(self, ids, model=None):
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
    def _note_records(self, model, ids):
        self._note(ids, model)

    def _write_down(self):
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

    name = fields.Char(readonly=True)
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
    kind = fields.Char(readonly=True)
    res_model = fields.Char(readonly=True)
    res_id = fields.Many2oneReference(model_field="res_model", readonly=True)
    record_name = fields.Char(string="Where", readonly=True)
    changed_at = fields.Datetime(default=fields.Datetime.now, index=True)

    aside = fields.Boolean(help="From Ocost, and no record fits it for sure.")
    reading = fields.Selection([("full", "In full"), ("search", "For the search")])
    priority = fields.Integer(default=URGENT)
    next_try = fields.Datetime(default=fields.Datetime.now)
    tries = fields.Integer()
    told = fields.Char(help="A digest of the records Ocost was last told.")
    withdrawn = fields.Boolean(help="Taken out of Ocost: gone in Odoo.")
    forgotten = fields.Boolean(help="Deleted in Ocost: stays in Odoo, not sent again.")

    _attachment_uniq = models.UniqueIndex("(attachment)")
    _in_uniq = models.UniqueIndex("(connection_id, ocost_id) WHERE direction = 'in'")
    _todo_idx = models.Index("(priority, id) WHERE state = 'todo'")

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
                    FOR UPDATE SKIP LOCKED) RETURNING attachment"""
        )
        ids = sorted({r[0] for r in cr.fetchall()})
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

    def _attempt(self, work):
        """Runs one file's work; whatever happens, the next one comes."""
        self.ensure_one()
        connection = self.connection_id
        try:
            with self.env.cr.savepoint():
                work()
            connection._worked()
        except OcostError as e:
            if e.kind == "refused":
                self._set("held", connection._words(e))
                return
            if e.kind == "waits":
                self._later(True)
                return
            connection._failed(e)
            self._later(e.kind == "server")
        except Exception:
            _logger.exception("Ocost: file %s couldn't be synced", self.id)
            self._later(True)
            self.reason = self.env._("Something went wrong in Odoo. It is tried again.")

    def _later(self, its_fault):
        """Tried again: at once when only the network was away, else longer
        each time."""
        wait = 0
        if its_fault:
            self.tries += 1
            wait = min(60 * 2 ** min(self.tries, 9), 6 * 3600)
        self.next_try = fields.Datetime.now() + timedelta(seconds=wait)

    def _set(self, state, reason=False, **vals):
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
        self._attempt(self._reconcile)

    def _reconcile(self):
        """Makes Ocost hold what Odoo has now, whatever happened since."""
        attachment = self.env["ir.attachment"].browse(self.attachment).exists()
        wanted = attachment._ocost_connection() if attachment else None
        if not wanted:
            self._withdraw()
            self._set("gone", withdrawn=True)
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
        if self.forgotten:
            self._set("done", self.env._("Not in Ocost any more, kept in Odoo."))
            return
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

    def _records(self, rows):
        records = {}
        for attachment in (
            self.env["ir.attachment"].browse(rows.mapped("attachment")).exists()
        ):
            if attachment._ocost_connection() == self.connection_id:
                record = attachment._ocost_parent()._ocost_record()
                records[record["ref"]] = record
        return [records[k] for k in sorted(records)][:RECORDS]

    def _tell(self, attachment):
        client = self.connection_id._client()
        alike = self._alike()
        records = self._records(self | alike)
        digest = hashlib.sha256(
            json.dumps(records, sort_keys=True).encode()
        ).hexdigest()
        known = alike.filtered(lambda r: r.ocost_id and not r.forgotten)[:1]
        if (not self.ocost_id or self.withdrawn) and known:
            self.write({"ocost_id": known.ocost_id, "withdrawn": False, "told": False})
        if self.ocost_id and not self.withdrawn:
            if self.told != digest:
                try:
                    file = client.set_records(self.ocost_id, records)
                except OcostError as e:
                    if e.status != 404:
                        raise
                    self._forgotten()
                    return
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
            self.reading or "full",
        )
        self.write({"ocost_id": file["id"], "told": digest, "withdrawn": False})
        # The same bytes sent again keep the records they had: set ours.
        if {r["ref"] for r in file.get("records", [])} != {r["ref"] for r in records}:
            client.set_records(self.ocost_id, records)
        self._learn(file)

    def _withdraw(self):
        """Tells Ocost the records that are left: with none, it takes the file
        out of its search, unless somebody there holds it too."""
        if not self.ocost_id or self.withdrawn or self.forgotten:
            return
        try:
            self.connection_id._client().set_records(
                self.ocost_id, self._records(self._alike())
            )
        except OcostError as e:
            if e.status != 404:
                raise

    def _learn(self, file):
        """What Ocost says of the file, on each line of it."""
        status = file.get("status")
        documents = file.get("documents") or []
        kind = file.get("kind") or (documents[0].get("kind") if documents else False)
        for row in self:
            if row.withdrawn or row.forgotten:
                continue
            state, reason = "reading", False
            if status in READ:
                state = "filed" if row.aside else "done"
            elif status in ("not_read", "failed", "needs_company"):
                state, reason = "unread", self.env._("Ocost couldn't read it.")
            if (row.state, row.kind or False) != (state, kind or row.kind or False):
                row._set(state, reason, kind=kind or row.kind)

    def _forgotten(self):
        """Deleted in Ocost: Odoo keeps its file, and never sends it again."""
        for row in self:
            if not row.attachment:
                row.unlink()  # Never arrived here: nothing to keep.
            elif not row.withdrawn:
                row._set(
                    "done",
                    self.env._("Not in Ocost any more, kept in Odoo."),
                    forgotten=True,
                )

    # One file from Ocost

    def _announced(self, connection, file):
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
        self.create(
            {
                "connection_id": connection.id,
                "direction": "in",
                "ocost_id": file["id"],
                "sha256": file.get("content_hash"),
                "name": file.get("name"),
                "kind": file.get("kind"),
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
        client = connection._client()
        try:
            document = client.document(self.ocost_id)
        except OcostError as e:
            if e.status not in (404, 409):
                raise
            document = {}
        try:
            content = client.content(self.ocost_id)
        except OcostError as e:
            if e.status == 404:
                self.unlink()
                return
            raise
        sha256 = hashlib.sha256(content).hexdigest()
        if self.sha256 and self.sha256 != sha256:
            raise OcostError("server")
        # The same bytes may hang in Odoo already, not sent yet.
        attachment = self._here(content)
        company = connection.company_id
        # As Odoo itself (the job's user), in the company of the connection.
        place = self.with_company(company).with_context(
            allowed_company_ids=company.ids, tracking_disable=False
        )
        if not attachment:
            attachment = place._place(document, content)
        row = self.search([("attachment", "=", attachment.id)])
        if row:  # On its way out as this came in: one line is enough.
            row.write({"ocost_id": self.ocost_id, "sha256": sha256})
            self.unlink()
            return
        record = attachment._ocost_parent()
        self.write(
            {
                "attachment": attachment.id,
                "sha1": attachment.checksum,
                "sha256": sha256,
                "res_model": record._name,
                "res_id": record.id,
                "record_name": record.display_name,
                "kind": document.get("kind") or self.kind,
                "priority": URGENT,
                "next_try": fields.Datetime.now(),
            }
        )
        # Still to do: tell Ocost where it went (`_tell`).
        connection._wake()

    def _here(self, content):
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

    def _attach(self, record, content):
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

    def _place(self, document, content):
        """Where a file from Ocost goes, never guessed: on the one record it
        names by an exact number, else into the list "From Ocost". The apps'
        own modules know more places."""
        record = self._named(document)
        if record:
            return self._attach(record, content)
        self.aside = True
        return self._place_aside(document, content)

    def _place_aside(self, document, content):
        return self._attach(self, content)

    def _named(self, document, models_=()):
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

    def _fits(self, record):
        company = "company_id" in record._fields and record.company_id
        return not company or company == self.connection_id.company_id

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
    def _step_back(self):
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
            known = connection._client().known(sorted(set(rows.mapped("sha256"))))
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
            ],
            order="id",
            limit=HASHES,
        )
        if not rows:
            connection.compared_at = fields.Datetime.now()
            return
        Attachment = self.env["ir.attachment"]
        attachments = Attachment.browse(rows.mapped("attachment")).exists()
        here = {a.id for a in attachments if a._ocost_connection() == connection}
        known = connection._client().known(sorted(set(rows.mapped("sha256"))))
        again = {"state": "todo", "next_try": fields.Datetime.now()}
        for row in rows:
            if row.attachment not in here:
                row.write(again)
            elif row.sha256 not in known:
                if row.state != "held":
                    row.write({**again, "ocost_id": False, "told": False})
            else:
                file = known[row.sha256]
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
            if self.res_model in self.env and self.res_model != OWN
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
    def _statuses(self):
        """The states in words, for "In sync"."""
        return dict(self._fields["state"]._description_selection(self.env))

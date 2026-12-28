from odoo import api, fields, models

from ..client import Json

CLOSED = ("people", "private", "bank", "unread")


class OcostFolder(models.Model):
    """A folder of Ocost's in Odoo, all of them under one named "Ocost".

    Who sees it is Odoo's to say: at first its administrators alone. A new one
    starts as its parent is, but people's papers and private contracts always
    start closed. No sync ever changes a folder's sharing.
    """

    _name = "ocost.folder"
    _description = "Folder from Ocost"
    _parent_store = True
    _order = "complete_name, id"
    _rec_name = "complete_name"

    connection_id = fields.Many2one(
        "ocost.connection", required=True, readonly=True, ondelete="cascade"
    )
    company_id = fields.Many2one(related="connection_id.company_id", store=True)
    ocost_id = fields.Char(
        readonly=True,
        help="Empty for the one above them all; a closed one's kind, "
        "as Ocost has no folder for it.",
    )
    kind = fields.Selection(
        [
            ("root", "Ocost"),
            ("folder", "Folder"),
            ("project", "Project"),
            ("people", "People's papers"),
            ("private", "Private contracts"),
            ("bank", "Bank statements"),
            ("unread", "Not read"),
        ],
        required=True,
        readonly=True,
        default="folder",
    )
    name = fields.Char(required=True)
    given_name = fields.Char(help="Its name in Ocost, to know a new name in Odoo.")
    parent_id = fields.Many2one("ocost.folder", readonly=True, ondelete="cascade")
    parent_path = fields.Char(index=True)
    complete_name = fields.Char(
        string="Path", compute="_compute_complete_name", store=True, recursive=True
    )
    group_ids = fields.Many2many("res.groups", string="Groups who see it")
    user_ids = fields.Many2many(
        "res.users", string="People who see it", domain=[("share", "=", False)]
    )

    _sql_constraints = [
        (
            "ocost_uniq",
            "unique (connection_id, ocost_id)",
            "Each folder is there once.",
        )
    ]

    @api.depends("name", "parent_id.complete_name")
    def _compute_complete_name(self):
        for folder in self:
            above = folder.parent_id.complete_name
            folder.complete_name = f"{above} / {folder.name}" if above else folder.name

    def write(self, vals):
        res = super().write(vals)
        if "name" in vals:
            self._renamed()
        return res

    def _renamed(self):
        """What lies in it is somewhere else now, for Ocost."""
        rows = self.env["ocost.file"].sudo()  # the job's lines
        rows.search([("folder_id", "child_of", self.ids)])._again()

    @api.model
    def _root(self, connection):
        root = self.search(
            [("connection_id", "=", connection.id), ("kind", "=", "root")], limit=1
        )
        return root or self.create(
            {"connection_id": connection.id, "kind": "root", "name": "Ocost"}
        )

    @api.model
    def _of(self, connection, file: Json):
        """Where Ocost has this file, its folders made or renamed on the way.
        A closed one ends the way: what is confidential lies there and never in
        the folder named after it, which may be shared."""
        path = file.get("folders")
        if path is None:
            project = file.get("project")
            path = [{**project, "kind": "project"}] if project else []
        folder = self._root(connection)
        for step in path:
            folder = folder._below(step)
            if folder.kind in CLOSED:
                break
        return folder

    def _below(self, step: Json):
        kind = step.get("kind")
        if kind in CLOSED:  # In our own words, one of each.
            step = {"id": kind, "name": self._closed_names()[kind]}
        found = self.search(
            [
                ("connection_id", "=", self.connection_id.id),
                ("ocost_id", "=", step["id"]),
            ]
        )
        if found:
            found._given(step["name"])
            return found
        kind = kind if kind in dict(self._fields["kind"].selection) else "folder"
        return self.create(
            {
                "connection_id": self.connection_id.id,
                "ocost_id": step["id"],
                "kind": kind,
                "name": step["name"],
                "given_name": step["name"],
                "parent_id": self.id,
                "group_ids": False if kind in CLOSED else [(6, 0, self.group_ids.ids)],
                "user_ids": False if kind in CLOSED else [(6, 0, self.user_ids.ids)],
            }
        )

    @api.model
    def _closed_names(self) -> dict[str, str]:
        return {
            "people": self.env._("Pay slips and medical documents"),
            "private": self.env._("Private contracts"),
            "bank": self.env._("Bank statements"),
            "unread": self.env._("Not read"),
        }

    def _known_as(self) -> str | None:
        """Its id in Ocost; a closed one has none there."""
        return None if self.kind in CLOSED else self.ocost_id or None

    def _given(self, name: str) -> None:
        """Renamed in Ocost: here too, unless Odoo calls it otherwise."""
        if self.given_name != name:
            if self.name == self.given_name:
                self.name = name
            self.given_name = name

    @api.model
    def _says_closed(self, file: Json) -> bool:
        """Whether Ocost has this file among people's papers, private contracts,
        bank statements, or those it couldn't read: any of them, for all it
        knows."""
        return any(step.get("kind") in CLOSED for step in file.get("folders") or [])

    def _is_closed(self) -> bool:
        """Whether it, or one above it, holds papers no record may show."""
        while self:
            if self.kind in CLOSED:
                return True
            self = self.parent_id
        return False

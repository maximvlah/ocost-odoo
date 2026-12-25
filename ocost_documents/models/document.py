from odoo import models

from odoo.addons.ocost.models.folder import CLOSED


class DocumentsDocument(models.Model):
    _inherit = "documents.document"

    def write(self, vals):
        """A folder moved, renamed or thrown away takes what is in it along."""
        res = super().write(vals)
        if (
            {"folder_id", "owner_id", "active", "name"} & vals.keys()
            and self.env["ocost.connection"]._running()
            and any(d.type == "folder" for d in self)
        ):
            # sudo: every file in it, whoever may see it.
            inside = self.sudo().with_context(active_test=False)
            inside = inside.search([("id", "child_of", self.ids)])
            self.env["ocost.outbox"]._note_records(self._name, inside.ids)
            if "name" in vals:
                folders = self.env["ocost.folder"].sudo()  # their names follow
                for folder in folders.search([("document_id", "in", self.ids)]):
                    if folder.name != folder.document_id.name:
                        folder.name = folder.document_id.name
        return res

    # Sharing

    def action_update_access_rights(self, *args, **kwargs):
        """Sharing a folder shares all below it. Not so the folders with
        confidential files: each is shared on its own, never by the way."""
        apart = self.browse()
        if not kwargs.get("no_propagation"):
            # sudo: they are to stay as they are, seen or not.
            apart = self.sudo()._ocost_closed_below()
        before = {document: document._ocost_access() for document in apart}
        res = super().action_update_access_rights(*args, **kwargs)
        self.env.flush_all()
        apart.invalidate_recordset()
        for document, access in before.items():
            document._ocost_set_access(access)
        return res

    def _ocost_closed_below(self):
        """What lies in closed folders under these, unless one was named."""
        everything = self.with_context(active_test=False)
        closed = self.env["ocost.folder"].search(
            [("kind", "in", CLOSED), ("document_id", "!=", False)]
        )
        closed = everything.search(
            [
                ("id", "in", closed.document_id.ids),
                ("id", "child_of", self.ids),
                ("id", "not in", self.ids),
            ]
        )
        if not closed:
            return closed
        inside = everything.search([("id", "child_of", closed.ids)])
        named = self.filtered(lambda d: d in inside)  # shared on its own
        if named:
            inside -= everything.search([("id", "child_of", named.ids)])
        return inside

    def _ocost_access(self):
        """Who sees it, as Documents keeps it: all employees, by link, whom."""
        self.ensure_one()
        people = {
            (access.partner_id or access.group_id): (
                access.role,
                access.expiration_date,
            )
            for access in self.access_ids
            if access.role
        }
        return self.access_internal, self.access_via_link, people

    def _ocost_set_access(self, access):
        """Sets exactly that, on this one alone."""
        self.ensure_one()
        internal, link, people = access
        now = self._ocost_access()
        if now == access:
            return
        change = dict.fromkeys(now[2].keys() - people.keys(), (False, False))
        change |= {p: v for p, v in people.items() if now[2].get(p) != v}
        self.action_update_access_rights(
            access_internal=internal,
            access_via_link=link,
            partners=self._ocost_only("res.partner", change),
            groups=self._ocost_only("res.group.functional", change),
            no_propagation=True,
        )

    def _ocost_only(self, model, change):
        """Those of one model: people, or whole groups."""
        return {who.id: v for who, v in change.items() if who._name == model} or None

    # What goes to Ocost

    def _ocost_there(self):
        return super()._ocost_there() and self.active

    def _ocost_shared(self):
        """Never what lies in one person's own drive, in the folders of the HR
        apps, or, put there in Odoo, in a folder closed for confidential files."""
        if not super()._ocost_shared():
            return False
        folders, folder = self.browse(), self.folder_id
        while folder and folder not in folders:
            folders |= folder
            folder = folder.folder_id
        top = folders[-1:] or self
        if top.owner_id and top.owner_id != self.env.ref("base.user_root"):
            return False
        closed = self.env["ocost.folder"].search(
            [("kind", "in", CLOSED), ("document_id", "in", folders.ids)]
        )
        return not closed and not folders & self._ocost_people_folders()

    def _ocost_people_folders(self):
        company = self.env["res.company"]
        names = [
            name
            for name, field in company._fields.items()
            if field.type == "many2one"
            and field.comodel_name == self._name
            and "hr" in (field._module or "").split("_")
        ]
        folders = self.browse()
        for one in company.search([]):
            for name in names:
                folders |= one[name]
        return folders

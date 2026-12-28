from collections import defaultdict

from odoo import models
from odoo.osv.expression import AND

from odoo.addons.ocost.models.folder import CLOSED

# Who sees it: all employees, whoever has the link, and each partner's role with
# its last day.
Access = tuple[str, str, dict[int, tuple]]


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
            self.env["ocost.outbox"]._note_folders(self.ids)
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
        if not self.env.context.get("ocost_alone"):
            # sudo: they are to stay as they are, seen or not.
            apart = self.sudo()._ocost_closed_below()
        before = {document: document._ocost_access() for document in apart}
        res = super().action_update_access_rights(*args, **kwargs)
        self.env.flush_all()
        apart.invalidate_recordset()
        apart._ocost_set_accesses(before)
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

    def _ocost_access(self) -> Access:
        """Who sees it, as Documents keeps it: all employees, by link, whom."""
        self.ensure_one()
        people = {
            access.partner_id.id: (access.role, access.expiration_date)
            for access in self.access_ids
            if access.role and access.partner_id
        }
        return self.access_internal, self.access_via_link, people

    def _ocost_set_access(self, access: Access) -> None:
        """Sets exactly that, on these alone and nothing below them."""
        self._ocost_set_accesses(dict.fromkeys(self, access))

    def _ocost_set_accesses(self, wanted: dict) -> None:
        """Each as wanted. Those that need the same change get it at once: a
        closed folder may hold thousands."""
        alike = defaultdict(self.browse)
        for document in self:
            internal, link, people = wanted[document]
            now = document._ocost_access()
            if now == wanted[document]:
                continue
            change = dict.fromkeys(now[2].keys() - people.keys(), (False, False))
            change |= {p: v for p, v in people.items() if now[2].get(p) != v}
            alike[internal, link, frozenset(change.items())] |= document
        for (internal, link, change), documents in alike.items():
            documents.with_context(ocost_alone=True).action_update_access_rights(
                access_internal=internal,
                access_via_link=link,
                partners=dict(change) or None,
            )

    def _get_access_update_domain(self):
        """Odoo 18 always goes on to all below: not with `ocost_alone`."""
        domain = super()._get_access_update_domain()
        if self.env.context.get("ocost_alone"):
            domain = AND([domain, [("id", "in", self.ids)]])
        return domain

    # What goes to Ocost

    def _ocost_there(self) -> bool:
        return super()._ocost_there() and self.active

    def _ocost_shared(self) -> bool:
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


class OcostOutbox(models.Model):
    _inherit = "ocost.outbox"

    def _inside(self, folders: list[int]) -> list[int]:
        documents = self.env["documents.document"].with_context(active_test=False)
        inside = documents.search(
            [("id", "child_of", folders), ("attachment_id", "!=", False)]
        )
        return inside.attachment_id.ids if folders else []

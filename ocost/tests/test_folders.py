from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import mute_logger

from ..models.folder import CLOSED
from .common import WithOcost, pdf

TOWER = {"id": "f-1", "name": "Tower B", "kind": "project"}
GARAGE = {"id": "f-2", "name": "Garage", "kind": "project"}
PLANS = {"id": "f-3", "name": "Plans", "kind": "folder"}
# Ocost has no folder for these: no id, and before the folder the file is in.
PAPERS = {"id": None, "name": "Pay and health", "kind": "people"}
PRIVATE = {"id": None, "name": "Private contracts", "kind": "private"}


@tagged("post_install", "-at_install")
class TestFolders(WithOcost, HttpCase):
    """Files from Ocost in Odoo: where they lie, who gets at them by every way
    there is, and what a change on either side does to the other. The same tests
    with the addon's own list and with Enterprise's Documents."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.start_ocost()
        cls.documents = "documents.document" in cls.env
        cls.member, cls.clerk = (
            new_test_user(cls.env, name, groups="base.group_user", password=name * 2)
            for name in ("member", "clerk")
        )
        cls.partner = cls.env["res.partner"].create({"name": "Aufzug West KG"})

    def arrive(self, name="Plan.pdf", text="lift plan", folders=(TOWER,), **document):
        file_id = self.ocost.upload(name, pdf(text), folders=folders, **document)
        self.sync()
        return self.env["ocost.file"].search([("ocost_id", "=", file_id)])

    def sync(self):
        self.run_job("fetch")
        self.run_job()

    def file(self, row):
        return self.env["ir.attachment"].browse(row.attachment)

    def folder(self, step=None):
        kind: list = [("kind", "=", "root")]
        if step:
            kind = [("ocost_id", "=", step["id"] or step["kind"])]
        return self.env["ocost.folder"].search(kind)

    def share(self, folder, user, on=True):
        """As an administrator does it, by Odoo's own means."""
        if self.documents:
            role = ("view" if on else False, False)
            folder._document().action_update_access_rights(
                partners={user.partner_id.id: role}
            )
        else:
            change = (4 if on else 3, user.id)
            folder.with_user(self.env.ref("base.user_admin")).write(
                {"user_ids": [change]}
            )

    def ways(self, user, row):
        """Every way to a file, and whether it opened."""
        self.env.flush_all()
        self.env.invalidate_all()
        env = self.env(user=user, su=False)
        file = env["ir.attachment"].browse(row.attachment)
        ask = env["ocost.connection"].search_documents
        word = self.file(row).name[:6]
        ways = {"search": file.id in [r["id"] for r in ask("lift")["results"]]}
        with self.ocost_down():
            ways["name"] = file.id in [r["id"] for r in ask(word)["results"]]
        ways["id"] = file.has_access("read")
        ways["list"] = bool(env["ir.attachment"].search([("id", "=", file.id)]))
        pages = {"download": f"/web/content/{file.id}?download=1"}
        pages["preview"] = f"/web/content/{file.id}"
        if self.documents:
            document = self.env["documents.document"].search(
                [("attachment_id", "=", file.id)]
            )
            ways["app"] = bool(
                env["documents.document"].search([("id", "=", document.id)])
            )
            for page in ("content", "thumbnail"):
                token = document.access_token
                pages[f"link {page}"] = f"/documents/{page}/{token}"
        else:
            ways["app"] = bool(env["ocost.file"].search([("id", "=", row.id)]))
        self.authenticate(user.login, user.login * 2)
        for way, page in pages.items():
            answer = self.url_open(page)
            ways[way] = answer.ok and answer.content.startswith(b"%PDF")
        if not ways.pop("link thumbnail", False):
            return ways
        return {**ways, "link thumbnail": True}

    def assertOpen(self, user, row):
        ways = self.ways(user, row)
        self.assertEqual(ways, dict.fromkeys(ways, True))

    def assertClosed(self, user, row):
        ways = self.ways(user, row)
        self.assertEqual(ways, dict.fromkeys(ways, False))

    # Who sees it

    def test_administrators_alone_until_it_is_shared(self):
        row = self.arrive()
        self.assertClosed(self.clerk, row)
        self.assertFalse(self.connection.shared)
        self.share(self.folder(TOWER), self.member)
        self.env.invalidate_all()
        self.assertTrue(self.connection.shared)
        self.assertOpen(self.member, row)
        self.assertClosed(self.clerk, row)
        self.share(self.folder(TOWER), self.member, on=False)
        self.assertClosed(self.member, row)
        with self.assertRaises(AccessError):
            self.file(row).with_user(self.clerk).read(["raw"])

    def test_a_new_folder_starts_as_the_one_above_it(self):
        self.arrive("First.pdf", "first", [])
        self.share(self.folder(), self.member)
        row = self.arrive()
        self.assertOpen(self.member, row)
        self.assertClosed(self.clerk, row)

    def test_confidential_folders_start_closed_and_stay_so(self):
        """Under a shared one, and when the one above is shared after."""
        self.arrive("First.pdf", "first", [])
        self.share(self.folder(), self.member)
        slip = self.arrive("Payslip.pdf", "lift slip", [PAPERS])
        contract = self.arrive("Contract.pdf", "lift contract", [PRIVATE, PLANS])
        for row in (slip, contract):
            self.assertClosed(self.member, row)
        self.share(self.folder(), self.clerk)
        if self.documents:
            group = self.env["res.group.functional"].create(
                {"name": "Site", "user_ids": [(4, self.clerk.id)]}
            )
            self.folder()._document().action_update_access_rights(
                access_internal="view", groups={group.id: ("view", False)}
            )
        for row in (slip, contract):
            self.assertClosed(self.clerk, row)
            self.assertClosed(self.member, row)
        self.share(self.folder(PAPERS), self.clerk)
        self.assertOpen(self.clerk, slip)
        self.assertClosed(self.clerk, contract)
        self.assertClosed(self.member, slip)

    def test_a_confidential_file_of_a_shared_project_stays_closed(self):
        """Ocost names the closed folder first and then the project's, which
        many may see here: the file lies in the closed one alone."""
        open_row = self.arrive("Plan.pdf", "lift plan", [TOWER])
        self.share(self.folder(TOWER), self.member)
        self.assertOpen(self.member, open_row)
        for i, kind in enumerate(CLOSED):
            closed = {"id": None, "name": "Closed", "kind": kind}
            row = self.arrive(f"C{i}.pdf", f"lift secret {i}", [closed, TOWER])
            self.assertEqual(row.folder_id.kind, kind)
            self.assertNotEqual(row.folder_id, self.folder())
            self.assertClosed(self.member, row)
            said = self.ocost.files[row.ocost_id]["said"]["folders"]
            self.assertEqual([f["id"] for f in said], [None])
            self.ocost.change(open_row.ocost_id, folders=[closed, TOWER])
            self.sync()
            self.assertEqual(open_row.folder_id.kind, kind)
            self.assertClosed(self.member, open_row)
        self.assertEqual(self.folder().name, "Ocost")

    def test_confidential_files_are_no_bill_and_on_no_record(self):
        belongs = [{"record": {"ref": f"res.partner,{self.partner.id}"}}]
        for name, folder in (("A.pdf", PAPERS), ("B.pdf", PRIVATE)):
            row = self.arrive(
                name,
                name,
                [folder],
                kind="invoice",
                direction="incoming",
                belongs_to=belongs,
            )
            self.assertTrue(row.aside)
            self.assertNotIn(row.res_model, ("account.move", "res.partner"))

    def test_a_sync_never_touches_the_sharing(self):
        row = self.arrive()
        self.share(self.folder(TOWER), self.member)
        self.ocost.rename_folder({**TOWER, "name": "Tower Beta"})
        self.ocost.change(row.ocost_id, "file.read")
        self.arrive("Second.pdf", "second", [{**TOWER, "name": "Tower Beta"}])
        self.assertEqual(self.folder(TOWER).name, "Tower Beta")
        self.assertOpen(self.member, row)

    def test_nobody_shares_but_who_may(self):
        self.arrive()
        with self.assertRaises(AccessError):
            self.folder(TOWER).with_user(self.clerk).write({"name": "Mine"})
        with self.assertRaises(AccessError):
            self.connection.with_user(self.clerk).action_share()

    # What changes on one side

    def test_moved_in_ocost(self):
        row = self.arrive()
        self.share(self.folder(TOWER), self.member)
        self.ocost.change(row.ocost_id, folders=[GARAGE])
        self.sync()
        self.assertEqual(row.folder_id, self.folder(GARAGE))
        self.assertClosed(self.member, row)

    def test_it_becomes_a_pay_slip(self):
        """Seen as one only later: out of the shared folder at once."""
        row = self.arrive()
        self.share(self.folder(), self.member)
        self.share(self.folder(TOWER), self.member)
        self.assertOpen(self.member, row)
        self.ocost.change(row.ocost_id, folders=[PAPERS])
        self.sync()
        self.assertClosed(self.member, row)

    def test_becomes_confidential_wherever_a_person_moved_it(self):
        row = self.arrive()
        self.arrive("Other.pdf", "other", [GARAGE])
        self.share(self.folder(GARAGE), self.member)
        self.move(row, self.folder(GARAGE))
        if self.documents:
            self.share_file(row)
        self.sync()
        self.assertOpen(self.member, row)
        self.ocost.change(row.ocost_id, folders=[PAPERS])
        self.sync()
        self.assertClosed(self.member, row)
        self.assertFalse(row.confidential, "nothing left to look at")

    def share_file(self, row):
        row._document().action_update_access_rights(
            partners={self.member.partner_id.id: ("view", False)}
        )

    def test_confidential_on_a_record_is_said_once(self):
        """There a person decides: Odoo's administrators see it "In sync"."""
        attachment = self.attach(self.partner, "lift contract", "Private.pdf")
        self.sync()
        row = self.line(attachment)
        connection = self.env["ocost.connection"]
        status = connection.with_company(self.company).sync_status
        self.assertFalse(status()["look"])
        for _i in range(2):
            self.ocost.change(row.ocost_id, folders=[PRIVATE])
            self.sync()
        self.assertEqual([x["id"] for x in status()["look"]], [row.id])
        self.assertEqual(attachment.res_id, self.partner.id)
        row.action_seen()
        self.ocost.change(row.ocost_id, folders=[PRIVATE])
        self.sync()
        self.assertFalse(status()["look"], "said once")

    def test_what_ocost_made_is_no_bill(self):
        file_id = self.ocost.upload(
            "Our invoice.pdf", pdf("ours"), kind="invoice", direction="incoming"
        )
        self.ocost.files[file_id]["made_in_ocost"] = True
        self.ocost.events.clear()
        self.ocost.change(file_id, "file.created")
        self.sync()
        row = self.env["ocost.file"].search([("ocost_id", "=", file_id)])
        self.assertTrue(row.aside)

    def test_moved_before_it_was_fetched(self):
        """Nothing of Odoo's moves in its place."""
        self.ocost.upload("Plan.pdf", pdf("plan"), folders=[TOWER])
        with patch.object(type(self.env["ocost.file"]), "_bring_all"):
            self.run_job("fetch")
        row = self.env["ocost.file"].search([])
        self.ocost.change(row.ocost_id, folders=[GARAGE])
        self.sync()
        self.assertEqual(row.folder_id, self.folder(GARAGE))
        self.assertTrue(self.file(row).exists())

    def test_moved_in_odoo_first(self):
        row = self.arrive()
        self.arrive("Other.pdf", "other", [GARAGE])
        self.arrive("Third.pdf", "third", [PLANS])
        self.move(row, self.folder(GARAGE))
        self.sync()
        said = self.ocost.files[row.ocost_id]["said"]["folders"]
        self.assertEqual([f["name"] for f in said], ["Garage"])
        self.assertEqual(said[0]["id"], GARAGE["id"])
        self.ocost.change(row.ocost_id, folders=[PLANS])
        self.sync()
        said = self.ocost.files[row.ocost_id]["said"]["folders"]
        self.assertEqual([f["name"] for f in said], ["Garage"], "Odoo's stands")

    def move(self, row, folder):
        if self.documents:
            row._document().folder_id = folder._document()
        else:
            row.with_user(self.env.ref("base.user_admin")).folder_id = folder

    def test_renamed_on_either_side(self):
        row = self.arrive()
        self.ocost.change(row.ocost_id, "file.renamed", name="Plan 2.pdf")
        self.sync()
        self.assertEqual(self.file(row).name, "Plan 2.pdf")
        self.file(row).name = "Plan 3.pdf"
        self.ocost.change(row.ocost_id, "file.renamed", name="Plan 4.pdf")
        self.sync()
        self.assertEqual(self.file(row).name, "Plan 3.pdf", "both at once: Odoo's")
        self.assertEqual(self.ocost.files[row.ocost_id]["name"], "Plan 3.pdf")

    def test_a_change_waits_through_ocosts_news(self):
        """A file renamed in Odoo while Ocost says it was read: still told."""
        attachment = self.attach(self.partner, "lift offer", "Before.pdf")
        self.run_job()
        row = self.line(attachment)
        attachment.name = "After.pdf"
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.env["ocost.file"]._empty_outbox()
        self.ocost.change(row.ocost_id, "file.not_read", status="not_read")
        self.sync()
        self.assertEqual(self.ocost.files[row.ocost_id]["name"], "After.pdf")

    def test_what_ocost_could_not_read_comes_closed(self):
        """And goes where it belongs once it was read."""
        unread = {"id": None, "name": "Unread", "kind": "unread"}
        self.arrive("First.pdf", "first", [])
        self.share(self.folder(), self.member)
        file_id = self.ocost.upload("Scan.pdf", pdf("lift scan"), folders=[unread])
        self.ocost.files[file_id]["status"] = "not_read"
        self.ocost.events.pop()
        self.connection.list_until = False
        self.sync()
        row = self.env["ocost.file"].search([("ocost_id", "=", file_id)])
        self.assertClosed(self.member, row)
        self.ocost.change(file_id, status="read", folders=[])
        self.sync()
        self.assertOpen(self.member, row)

    def test_past_the_plan_a_file_waits_for_its_day(self):
        self.ocost.plan = {"included": 200, "left": 1, "renews_on": "2027-01-01"}
        self.attach(self.partner, "the last one")
        self.run_job()
        late = self.attach(self.partner, "one too many")
        self.run_job()
        self.sync()
        row = self.line(late)
        self.assertEqual((row.state, row.over_plan), ("unread", True))
        self.assertEqual(row.reason, "Your plan is used up. Read from 01/01/2027.")
        said = self.env["ocost.connection"].sync_status()["over_plan"]
        self.assertIn("Documents that wait: 1.", said)
        self.assertIn("01/01/2027", said)
        self.ocost.files[row.ocost_id]["reason"] = None
        self.ocost.change(row.ocost_id, "file.read", status="read")
        self.sync()
        self.assertEqual((row.state, row.over_plan), ("done", False))
        self.assertFalse(self.env["ocost.connection"].sync_status()["over_plan"])

    def test_a_pay_slip_sent_for_the_search_alone(self):
        """Nobody knows what it is until it is read in full, which waits for
        the plan. All the while Odoo finds it, for whom Odoo lets open it."""
        self.ocost.plan = {"included": 200, "left": 0, "renews_on": "2027-01-01"}
        attachment = self.attach(self.partner, "lift wages", "Old.pdf")
        self.env.cr.execute(
            "UPDATE ir_attachment SET create_date = '2020-01-01' WHERE id = %s",
            [attachment.id],
        )
        self.env.invalidate_all()
        self.sync()
        self.sync()  # what Ocost says of it comes a minute later
        row = self.line(attachment)
        connection = self.env["ocost.connection"]

        def found(user=None):
            asks = connection.with_user(user) if user else connection
            hits = asks.search_documents("wages")["results"]
            return attachment.id in [hit["id"] for hit in hits]

        self.assertEqual(self.ocost.files[row.ocost_id]["status"], "searchable")
        self.assertEqual((row.state, row.over_plan, found()), ("done", False, True))
        # Asked for in full, past the plan.
        self.ocost.change(
            row.ocost_id, "file.not_read", status="not_read", reason="limit"
        )
        self.sync()
        self.assertEqual(
            (row.over_plan, row.confidential, found()), (True, False, True)
        )
        # Read: only now it is known for a pay slip, and said once.
        self.ocost.change(
            row.ocost_id, "file.read", status="read", reason=None, folders=[PAPERS]
        )
        self.sync()
        self.assertEqual(
            (row.over_plan, row.confidential, found()), (False, "told", True)
        )
        self.assertEqual(attachment.res_model, "res.partner")
        self.assertTrue(found(self.member), "who may open the contact, as before")
        self.hide(self.partner)
        self.env.invalidate_all()
        self.assertFalse(found(self.member), "nor by a word of it")

    def test_how_long_it_takes(self):
        """From the pace of the last minutes, never from a number we know."""
        for i in range(4):
            self.attach(self.partner, f"done {i}")
        self.run_job()
        rows = self.env["ocost.file"].search([])
        now = fields.Datetime.now()
        for i, row in enumerate(rows):
            row.changed_at = now - timedelta(minutes=2 * i)  # 4 in 6 minutes
        self.env["ocost.file"].create(
            [
                {"connection_id": self.connection.id, "attachment": -i, "state": "todo"}
                for i in range(1, 21)
            ]
        )
        self.assertEqual(self.connection._pace(), (20, 30))
        rows.changed_at = now - timedelta(hours=1)
        self.assertEqual(self.connection._pace(), (20, None))

    def test_a_name_ocost_writes_otherwise_is_no_new_name(self):
        row = self.arrive()
        self.file(row).name = "Plan A/B.pdf"
        self.sync()
        self.ocost.change(row.ocost_id, "file.renamed", name="Plan A-B.pdf")
        self.sync()
        self.assertEqual(self.file(row).name, "Plan A/B.pdf")

    def test_a_folder_renamed_in_odoo(self):
        row = self.arrive()
        self.folder(TOWER).name = "Turm B"
        self.ocost.rename_folder({**TOWER, "name": "Tower Beta"})
        self.sync()
        self.assertEqual(self.folder(TOWER).name, "Turm B")
        said = self.ocost.files[row.ocost_id]["said"]["folders"]
        self.assertEqual([f["name"] for f in said], ["Turm B"])

    def test_deleted_and_restored_in_ocost(self):
        row = self.arrive()
        self.share(self.folder(TOWER), self.member)
        self.ocost.delete(row.ocost_id)
        self.sync()
        self.assertTrue(self.file(row).exists(), "put away, not destroyed")
        self.assertFalse(self.ways(self.member, row)["app"])
        self.assertFalse(self.ways(self.member, row)["search"])
        self.assertFalse(self.sent(), "not sent back")
        self.ocost.restore(row.ocost_id)
        self.sync()
        self.assertOpen(self.member, row)

    def test_two_places_one_file_brought_back(self):
        first = self.attach(self.partner, "lift offer", "Offer.pdf")
        other = self.env["res.partner"].create({"name": "Seiltechnik West"})
        second = self.attach(other, "lift offer", "Copy.pdf")
        self.sync()
        file_id = self.line(first).ocost_id
        (first + second).unlink()
        self.sync()
        self.ocost.restore(file_id)
        self.sync()
        row = self.env["ocost.file"].search([("ocost_id", "=", file_id)])
        self.assertEqual(len(row), 1)
        self.assertTrue(self.file(row).exists())

    # Many deleted at once

    def many(self, files, held):
        """Files that came from Ocost, among so many the connection holds."""
        ids = [
            self.ocost.upload(f"{i}.pdf", pdf(f"file {i}"), folders=[TOWER])
            for i in range(files)
        ]
        self.sync()
        self.env["ocost.file"].create(
            [
                {"connection_id": self.connection.id, "ocost_id": f"x{i}"}
                for i in range(held - files)
            ]
        )
        self.before = self.connection.cursor
        for file_id in ids:
            self.ocost.delete(file_id)
        self.sync()
        rows = self.env["ocost.file"].search([("ocost_id", "in", ids)])
        return rows.filtered("put_away"), rows.filtered("deletion_waits")

    def test_sixty_of_a_hundred_wait_past_fifty(self):
        away, waiting = self.many(60, 100)
        self.assertEqual((len(away), len(waiting)), (50, 10))
        status = self.env["ocost.connection"].with_company(self.company).sync_status
        self.assertEqual(status()["deletions"], 10)
        # Nothing of theirs is told: that alone would answer.
        self.sync()
        self.connection.compared_at = False
        self.connection.compare_next = 0
        self.sync()
        self.assertEqual(len(waiting.filtered("deletion_waits")), 10)
        self.assertFalse(set(waiting.mapped("ocost_id")) & self.ocost.files.keys())
        self.connection.cursor = self.before  # the same events again
        self.sync()
        self.assertEqual(status()["deletions"], 10)
        # Names and new files go on.
        self.assertTrue(self.arrive("New.pdf", "new"))
        self.connection.action_keep()
        self.sync()
        self.assertEqual(status()["deletions"], 0)
        self.assertLessEqual(set(waiting.mapped("ocost_id")), self.ocost.files.keys())
        self.assertTrue(all(self.file(r).exists() for r in waiting))

    def test_forty_nine_of_a_hundred_are_followed(self):
        away, waiting = self.many(49, 100)
        self.assertEqual((len(away), len(waiting)), (49, 0))

    def test_sixty_of_five_thousand_are_followed(self):
        away, waiting = self.many(60, 5000)
        self.assertEqual((len(away), len(waiting)), (60, 0))

    def test_many_and_it_was_meant(self):
        _away, waiting = self.many(60, 100)
        with self.assertRaises(AccessError):
            self.connection.with_user(self.clerk).action_delete_too()
        self.connection.action_delete_too()
        self.sync()
        self.assertEqual(len(waiting.filtered("put_away")), 10)
        self.assertFalse(waiting.filtered("deletion_waits"))
        self.assertFalse(set(waiting.mapped("ocost_id")) & self.ocost.files.keys())

    def test_deleted_in_odoo(self):
        row = self.arrive()
        self.file(row).unlink()
        self.sync()
        self.assertIn(row.ocost_id, self.ocost.trash)
        self.assertTrue(self.ocost.trash[row.ocost_id]["said"]["deleted"])

    def test_deleted_in_ocost_it_stays_on_its_record(self):
        """Odoo says it keeps it, and Ocost takes its own back."""
        attachment = self.attach(self.partner, "lift offer", "Offer.pdf")
        self.sync()
        row = self.line(attachment)
        self.ocost.delete(row.ocost_id)
        self.sync()  # not heard yet, as Ocost counts it: asked again
        row.next_try = "2026-01-01 00:00:00"
        self.sync()
        self.assertTrue(attachment.exists())
        self.assertFalse(row.forgotten)
        self.assertIn(row.ocost_id, self.ocost.files)

    def test_deleted_in_odoo_and_brought_back_in_ocost(self):
        attachment = self.attach(self.partner, "lift offer", "Offer.pdf")
        self.sync()
        row = self.line(attachment)
        attachment.unlink()
        self.sync()
        self.assertIn(row.ocost_id, self.ocost.trash)
        self.ocost.restore(row.ocost_id)
        self.sync()
        self.assertTrue(self.file(row).exists(), "fetched again")
        self.assertEqual(row.folder_id, self.folder())

    def test_out_of_ocosts_sight_is_not_deleted(self):
        """A connection that may see less from now on: Odoo keeps what it has,
        where it was, for the same people."""
        row = self.arrive()
        self.share(self.folder(TOWER), self.member)
        hidden = self.ocost.files.pop(row.ocost_id)
        self.connection.compared_at = False
        self.connection.compare_next = 0
        self.sync()
        self.assertFalse(self.sent(), "nor is it sent back")
        self.ocost.files[row.ocost_id] = hidden
        self.assertOpen(self.member, row)

    def test_one_bad_event_holds_up_no_other(self):
        row = self.arrive()
        File = type(self.env["ocost.file"])
        self.ocost.change(row.ocost_id, folders=[GARAGE])
        self.ocost.upload("Next.pdf", pdf("next"))
        with (
            patch.object(File, "_changed_there", side_effect=ValueError("Boom")),
            mute_logger("odoo.addons.ocost.models.connection"),
        ):
            self.sync()
        self.assertTrue(self.env["ocost.file"].search([("name", "=", "Next.pdf")]))

    def test_what_is_not_read_yet_waits(self):
        """It could be a pay slip that nobody could read."""
        file_id = self.ocost.upload("Unread.pdf", pdf("unread"))
        self.ocost.files[file_id]["status"] = "not_read"
        self.ocost.events.clear()
        self.connection.list_until = False
        self.sync()
        self.assertFalse(self.env["ocost.file"].search([]))

    def test_the_same_change_twice(self):
        row = self.arrive()
        for _i in range(2):
            self.ocost.change(row.ocost_id, folders=[GARAGE])
        self.sync()
        self.sync()
        self.assertEqual(len(self.env["ocost.file"].search([])), 1)
        puts = len(self.sent("PUT"))
        self.connection.cursor = False
        self.sync()
        self.assertEqual(row.folder_id, self.folder(GARAGE))
        self.assertEqual(len(self.sent("PUT")), puts, "nothing new to say")

    def test_hours_apart(self):
        """No line for hours: everything is done once it is back."""
        row = self.arrive()
        with self.ocost_down():
            mine = self.attach(self.partner, "sent later", "Later.pdf")
            self.file(row).name = "Named meanwhile.pdf"
            self.sync()
        self.ocost.upload("Meanwhile.pdf", pdf("meanwhile"), folders=[TOWER])
        self.connection.retry_at = "2026-01-01 00:00:00"
        self.sync()
        self.sync()
        names = {f["name"] for f in self.ocost.files.values()}
        self.assertEqual(names, {"Named meanwhile.pdf", "Later.pdf", "Meanwhile.pdf"})
        self.assertTrue(self.line(mine).ocost_id)
        self.assertEqual(self.env["ocost.file"].search_count([]), 3)

    def test_two_companies_two_folders(self):
        second = self.env["res.company"].create({"name": "Zweite GmbH"})
        other = self.connect(second, "ocost_sk_second", "Zweite GmbH")
        self.ocost.upload("Theirs.pdf", pdf("lift theirs"), "Zweite GmbH")
        self.arrive()
        row = self.env["ocost.file"].search([("connection_id", "=", other.id)])
        self.assertEqual(row.company_id, second)
        self.env.ref("base.user_admin").company_ids += second
        self.assertNotEqual(row.folder_id, self.folder(TOWER).parent_id)
        if self.documents:  # to all employees: those of that company
            row.folder_id._document().action_update_access_rights(
                access_internal="view"
            )
        else:
            self.share(row.folder_id, self.member)
        self.assertClosed(self.member, row)

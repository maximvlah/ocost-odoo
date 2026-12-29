from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged

from .common import OcostCase, pdf


@tagged("post_install", "-at_install")
class TestSearch(OcostCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.clerk = new_test_user(cls.env, "clerk", groups="base.group_user")
        cls.portal = new_test_user(cls.env, "guest", groups="base.group_portal")

    def setUp(self):
        super().setUp()
        self.contract = self.attach(
            self.partner,
            "The yearly lift maintenance covers both lifts",
            "Contract.pdf",
        )
        self.scan = self.attach(self.partner, "a photo", "Scan.pdf")
        sha = self.env["ocost.file"]
        self.run_job()
        self.assertTrue(sha.search([]))
        self.ocost.pages[self.line(self.scan).sha256] = [
            "Lieferschein",
            "Fahrstuhl: Ersatzteile geliefert",
        ]

    def found(self, query, user=None, **filters):
        search = self.env["ocost.connection"].with_user(user or self.clerk)
        return search.search_documents(query, **filters)["results"]

    def names(self, *args, **kw):
        return [r["name"] for r in self.found(*args, **kw)]

    def test_by_words_and_by_meaning_a_scan_too(self):
        contract, scan = self.found("lift maintenance")
        self.assertEqual(
            [(r["name"], r["group"]) for r in (contract, scan)],
            [("Contract.pdf", "holds"), ("Scan.pdf", "similar")],
        )
        self.assertEqual(scan["passages"][0]["page"], 2)
        self.assertIn(["lift", True], contract["passages"][0]["parts"])
        [record] = contract["records"]
        self.assertEqual(
            (record["model"], record["id"]), ("res.partner", self.partner.id)
        )

    def test_marks_are_cut_as_python_counts(self):
        parts = self.env["ocost.connection"]._parts(
            {"text": "Ein 😀 Aufzug", "highlights": [[6, 12]]}
        )
        self.assertEqual(parts, [["Ein 😀 ", False], ["Aufzug", True]])

    def test_a_portal_user_never(self):
        with self.assertRaises(AccessError):
            self.found("lift", self.portal)
        with self.assertRaises(AccessError):
            self.env["ocost.connection"].with_user(self.portal).search_records("West")

    def test_a_record_rule_hides_its_file_and_says_nothing(self):
        self.hide(self.partner)
        search = self.env["ocost.connection"].with_user(self.clerk)
        fair = {"documents": [self.line(self.contract).ocost_id], "belongs": []}
        self.ocost.fairs = [fair]
        answer = search.search_documents("lift maintenance")
        self.assertEqual(
            answer,
            {
                "results": [],
                "offline": False,
                "words": "lift maintenance",
                "without": [],
                "events": [],
            },
        )
        with self.ocost_down():
            answer = search.search_documents("Contract")
        self.assertEqual(answer, {"results": [], "offline": True})

    def test_a_model_the_person_may_not_read(self):
        group = self.env["res.groups"].create({"name": "Tags"})
        category = self.env["res.partner.category"].create({"name": "Lifts"})
        self.env["ocost.scope"]._refresh()
        self.attach(category, "lift for few", "Few.pdf")
        self.env["ocost.scope"]._refresh()
        self.env["ocost.scope"].search([("model", "=", category._name)]).enabled = True
        model = self.env["ir.model"]._get_id(category._name)
        access = self.env["ir.model.access"].search([("model_id", "=", model)])
        access.write({"active": False})
        self.env["ir.model.access"].create(
            {"name": "Few", "model_id": model, "group_id": group.id, "perm_read": True}
        )
        self.run_job()
        self.assertNotIn("Few.pdf", self.names("lift"))
        self.clerk.group_ids += group
        self.assertIn("Few.pdf", self.names("lift"))

    def test_public_files_follow_their_record_too(self):
        self.contract.public = True
        self.hide(self.partner)
        self.assertFalse(self.found("lift maintenance"))

    def test_another_company(self):
        second = self.env["res.company"].create({"name": "Zweite GmbH"})
        self.connect(second, "ocost_sk_second", "Zweite GmbH")
        partner = self.env["res.partner"].create(
            {"name": "Only there", "company_id": second.id}
        )
        self.attach(partner, "lift of the second", "Second.pdf")
        self.run_job()
        self.assertNotIn("Second.pdf", self.names("lift"))
        self.clerk.company_ids += second
        both = self.env["ocost.connection"].with_user(self.clerk)
        both = both.with_context(allowed_company_ids=self.company.ids)
        one = both.search_documents("lift")["results"]
        self.assertNotIn("Second.pdf", [r["name"] for r in one], "not switched to it")
        both = both.with_context(allowed_company_ids=(self.company + second).ids)
        names = [r["name"] for r in both.search_documents("lift")["results"]]
        self.assertIn("Second.pdf", names)
        self.assertIn("Contract.pdf", names)

    def test_a_file_odoo_does_not_have_is_not_shown(self):
        self.ocost.upload("Only in Ocost.pdf", pdf("lift in Ocost alone"))
        self.assertNotIn("Only in Ocost.pdf", self.names("lift"))

    def test_deleted_here_not_there_yet(self):
        self.contract.unlink()
        self.assertNotIn("Contract.pdf", self.names("lift"))

    def test_asks_for_more_when_some_fall_away(self):
        hidden = self.env["res.partner"].create({"name": "Hidden"})
        for i in range(60):
            self.attach(hidden, f"cement {i}", f"H{i}.pdf")
        self.attach(self.partner, "cement for all", "Last.pdf")
        self.hide(hidden)
        self.run_job()
        self.assertEqual(self.names("cement"), ["Last.pdf"])

    def test_filters(self):
        self.ocost.documents[self.line(self.contract).sha256] = {
            "kind": "contract",
            "issue_date": "2024-03-03",
            "seller": {"name": "Aufzug West KG"},
        }
        for file in self.ocost.files.values():
            file["status"] = "read"
        self.assertEqual(self.names("lift", kind="contract"), ["Contract.pdf"])
        self.assertEqual(self.names("lift", until="2024-12-31"), ["Contract.pdf"])
        self.assertFalse(self.names("lift", since="2024-12-31"), "undated: no period")
        [scan] = [r for r in self.found("lift") if r["name"] == "Scan.pdf"]
        self.assertIn(" · added ", scan["line"], "no day of its own")
        other = self.env["res.partner"].create({"name": "Other"})
        self.assertFalse(self.names("lift", partner_id=other.id))
        self.assertEqual(len(self.names("lift", partner_id=self.partner.id)), 2)

    def asks(self, query, **kw):
        search = self.env["ocost.connection"].with_user(self.clerk)
        return search.search_documents(query, read=True, **kw)

    def reads(self, attachment, **document):
        line = self.line(attachment)
        self.ocost.documents[line.sha256] = document
        self.ocost.files[line.ocost_id]["status"] = "read"

    def test_a_sentence_sets_the_filters(self):
        query = "Angebote von letztem Monat über 500 Euro"
        self.ocost.sentences[query] = [
            {"field": "kind", "said": "Angebote", "values": ["quote"]},
            {"field": "issued", "since": "2026-11-01", "until": "2026-11-30"},
            {"field": "gross", "gross_min": 500, "currency": "EUR", "above": True},
        ]
        for file, gross, day in (
            (self.contract, 900, "2026-11-16"),
            (self.scan, 300, "2026-11-16"),
            (self.attach(self.partner, "late", "Late.pdf"), 900, "2026-12-01"),
        ):
            self.run_job()
            self.reads(
                file,
                kind="quote",
                issue_date=day,
                currency="EUR",
                totals={"gross": gross},
            )
        found = self.asks(query)
        self.assertEqual([r["name"] for r in found["results"]], ["Contract.pdf"])
        self.assertEqual(
            found["filled"],
            {"kind": "quote", "since": "2026-11-01", "until": "2026-11-30"},
        )
        [chip] = found["chips"]
        self.assertEqual(chip["field"], "gross")
        self.assertIn("500", chip["text"])
        # Taken off, it is no filter; its fields stay.
        found = self.asks(query, off=["gross"])
        names = {r["name"] for r in found["results"]}
        self.assertEqual(names, {"Contract.pdf", "Scan.pdf"})
        self.assertFalse(found["chips"])

    def test_a_period_asked_for_leaves_out_what_has_no_date(self):
        """Contracts of this year, none of them dated: the day they were added
        to Odoo is not theirs."""
        query = "lift contracts of this year"
        self.reads(self.contract, kind="contract")
        self.reads(self.scan, kind="contract", issue_date="2026-05-22")
        self.ocost.sentences[query] = [
            {"field": "kind", "said": "contracts", "values": ["contract"]},
            {"field": "issued", "since": "2000-01-01", "until": "2100-12-31"},
        ]
        names = [r["name"] for r in self.asks(query)["results"]]
        self.assertEqual(names, ["Scan.pdf"])

    def test_what_ocost_read_it_decides(self):
        """Ocost's "contracts" are fewer kinds than its public one: what its own
        Files leaves out isn't listed here either."""
        query = "lift contracts of May"
        self.reads(self.contract, kind="contract", issue_date="2026-05-22")
        self.ocost.sentences[query] = [
            {"field": "kind", "said": "contracts", "values": ["contract"]},
            {"field": "issued", "since": "2026-05-01", "until": "2026-05-31"},
        ]
        with patch.object(type(self.ocost), "says", lambda *_: False):
            self.assertFalse(self.asks(query)["results"])
        [found] = self.asks(query)["results"]
        self.assertEqual(found["name"], "Contract.pdf")

    def test_a_sum_beside_a_name_comes_first(self):
        self.reads(self.contract, kind="invoice", totals={"gross": 5.46})
        self.reads(self.scan, kind="invoice", totals={"gross": 1166.49})
        for said in ("1.166,49 €", "1166.49", "1,166.49 EUR", "-1166,49"):
            [first, second] = self.asks(f"lift {said}")["results"]
            self.assertEqual(first["name"], "Scan.pdf", said)
            self.assertEqual(second["name"], "Contract.pdf", said)
        # No sum: a day, a version, a number's end.
        for said in ("02.09.2026", "RE-1166.49", "1166.49.1", "1166"):
            first = self.asks(f"lift {said}")["results"][0]
            self.assertEqual(first["name"], "Contract.pdf", said)

    def test_a_sum_the_sentence_reads_itself(self):
        query = "lift over 5.46 euros"
        self.reads(self.contract, kind="invoice", totals={"gross": 5.46})
        self.reads(self.scan, kind="invoice", totals={"gross": 9})
        self.ocost.sentences[query] = [
            {"field": "gross", "gross_min": 5.46, "currency": "EUR", "above": True}
        ]
        names = [r["name"] for r in self.asks(query)["results"]]
        self.assertEqual(names, ["Scan.pdf"])

    def test_what_a_result_says(self):
        self.reads(
            self.scan,
            kind="invoice",
            number="7",
            issue_date="2026-11-05",
            currency="EUR",
            totals={"gross": 12},
        )
        [scan] = self.found("Lieferschein")
        self.assertEqual(scan["title"], "Aufzug West KG")
        self.assertIn("12", scan["amount"])
        self.assertTrue(scan["line"].startswith("Invoice 7 · "), scan["line"])
        self.assertTrue(scan["line"].endswith("2026 · Scan.pdf"), scan["line"])
        # Without a partner in Odoo: whom it is from, or whom ours is to.
        search = self.env["ocost.connection"]
        own = f"{self.env.company.name} - Jana"
        side = search._other_side
        self.assertEqual(side({"seller": "Seil AG", "buyer": own}), "Seil AG")
        self.assertEqual(side({"seller": own, "buyer": "Seil AG"}), "To Seil AG")
        self.assertEqual(side({"seller": own, "buyer": own}), own)
        self.assertIsNone(side({}))

    def test_a_form_s_dots_say_nothing(self):
        text = "Total ............ 48.60 ..... EUR 8736-8772"
        parts = self.env["ocost.connection"]._parts({"text": text, "highlights": []})
        self.assertEqual(parts, [["Total … 48.60 … EUR 8736-8772", False]])

    def test_a_partner_is_filled_in_when_it_is_one(self):
        self.ocost.sentences["contracts of West"] = [
            {"field": "party", "values": ["Aufzug West KG"]},
            {"field": "words", "said": "yearly", "values": ["yearly"]},
        ]
        found = self.asks("contracts of West")
        self.assertEqual(found["filled"]["partnerId"], self.partner.id)
        self.assertEqual([c["field"] for c in found["chips"]], ["words"])
        self.partner.copy({"name": "Aufzug West KG"})
        found = self.asks("contracts of West")
        self.assertFalse(found["filled"], "one of two, nobody knows which")
        self.assertEqual(found["chips"][0]["text"], "Aufzug West KG")

    def test_the_filters_of_files(self):
        euros = {"kind": "invoice", "currency": "EUR", "direction": "incoming"}
        self.reads(
            self.contract, **euros, totals={"gross": 900}, seller={"country": "DE"}
        )
        self.reads(self.scan, **euros, totals={"gross": 300}, due_date="2026-12-01")
        for more, names in (
            ({"gross_min": "500"}, ["Contract.pdf"]),
            ({"gross_min": "", "gross_max": "500"}, ["Scan.pdf"]),
            ({"country": "DE"}, ["Contract.pdf"]),
            ({"due_since": "2026-11-01"}, ["Scan.pdf"]),
            ({"direction": "outgoing"}, []),
            ({"currency": "EUR"}, ["Contract.pdf", "Scan.pdf"]),
        ):
            for query in ("", "lift"):
                self.assertCountEqual(self.names(query, more=more), names, more)
        found = self.asks("lift", more={"gross_min": "500", "category": "it"})
        self.assertEqual(
            [(c["field"], c["keys"]) for c in found["chips"]],
            [("gross", ["gross_min"]), ("category", ["category"])],
        )
        self.assertFalse(self.asks("", more={"direction": "sideways"})["results"])

    def test_the_filters_of_a_file_and_its_project(self):
        tower, offer = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2))
        self.reads(self.contract, project=tower, format="pdf", origin="email")
        self.reads(self.scan, project=offer, format="word", origin="api")
        for more in ({"project": tower}, {"format": "pdf"}, {"origin": "email"}):
            for query in ("", "lift"):
                self.assertEqual(self.names(query, more=more), ["Contract.pdf"], more)
        found = self.asks("lift", more={"project": tower, "format": "pdf"})
        self.assertEqual(
            [(c["text"], c["keys"]) for c in found["chips"]],
            [(tower, ["project"]), ("PDF", ["format"])],
        )
        self.assertEqual(len(self.names("lift", more={"project": "Tower B"})), 2)

    def test_the_format_of_what_ocost_only_made_searchable(self):
        for line in self.line(self.contract) + self.line(self.scan):
            self.ocost.files[line.ocost_id]["status"] = "searchable"
        names = self.names("lift", more={"format": "pdf", "origin": "api"})
        self.assertCountEqual(names, ["Contract.pdf", "Scan.pdf"])
        self.assertFalse(self.names("lift", more={"format": "excel"}))
        self.assertFalse(self.names("lift", more={"origin": "email"}))

    def test_a_projects_name_only_for_who_may_open_its_files(self):
        manager = new_test_user(
            self.env, "manager", groups="base.group_user,base.group_partner_manager"
        )
        self.ocost.choices = {
            "projects": [
                {
                    "id": "00000000-0000-4000-8000-000000000001",
                    "name": "Tower B",
                    "files": [self.line(self.contract).ocost_id],
                },
                {
                    "id": "00000000-0000-4000-8000-000000000002",
                    "name": "Takeover of West",
                    "files": ["00000000-0000-4000-8000-000000000009"],
                },
            ]
        }
        offers = self.env["ocost.connection"].with_user(manager)
        self.assertEqual(
            [name for _id, name in offers.search_choices()["project"]], ["Tower B"]
        )
        self.partner.sudo().company_id = self.env["res.company"].create({"name": "B"})
        self.assertFalse(offers.search_choices()["project"])
        self.ocost.choices = {}
        self.assertEqual(offers.search_choices()["site"], [])
        with self.assertRaises(AccessError):
            offers.with_user(self.portal).search_choices()

    def test_a_filter_goes_before_the_sentence(self):
        self.reads(self.contract, currency="USD")
        self.reads(self.scan, currency="EUR")
        found = self.asks("lift in dollars", more={"currency": "EUR"})
        self.assertEqual([r["name"] for r in found["results"]], ["Scan.pdf"])
        self.assertEqual([c["text"] for c in found["chips"]], ["EUR"])

    def test_a_filter_of_what_ocost_only_made_searchable(self):
        """Then Odoo's record decides, and what it doesn't know is no."""
        self.partner.country_id = self.env.ref("base.at")
        for line in self.line(self.contract) + self.line(self.scan):
            self.ocost.files[line.ocost_id]["status"] = "searchable"
        self.assertEqual(self.names("yearly", more={"country": "AT"}), ["Contract.pdf"])
        self.assertFalse(self.names("yearly", more={"country": "DE"}))
        self.assertFalse(self.names("yearly", more={"vat": "charged"}))
        found = self.names("", partner_id=self.partner.id, more={"country": "AT"})
        self.assertEqual(found, ["Scan.pdf", "Contract.pdf"])

    def test_a_card_by_its_last_digits(self):
        self.reads(self.contract, kind="receipt", account="Visa •••• 8188")
        self.reads(self.scan, kind="receipt", account="DE •••• 1234")
        said = {"field": "account", "values": ["8188"]}
        self.ocost.sentences["lift card ending 8188"] = [said]
        found = self.asks("lift card ending 8188")
        self.assertEqual([r["name"] for r in found["results"]], ["Contract.pdf"])
        self.assertIn("Visa •••• 8188", found["results"][0]["about"])
        self.assertEqual([c["text"] for c in found["chips"]], ["•••• 8188"])
        # And as a filter, where no more than digits is one.
        self.assertEqual(self.names("lift", more={"account": "1234"}), ["Scan.pdf"])
        self.assertEqual(len(self.names("lift", more={"account": "12"})), 2)

    def test_nothing_fits_what_hides_it(self):
        """Counted are those this person may open, not Ocost's own number."""
        query = "lift contracts in dollars"
        self.ocost.sentences[query] = [
            {"field": "kind", "values": ["contract"]},
            {"field": "currency", "values": ["USD"]},
        ]
        self.reads(self.contract, kind="contract", currency="EUR")
        self.reads(self.scan, kind="invoice", currency="USD")
        found = self.asks(query)
        self.assertFalse(found["results"])
        self.assertEqual(
            [(w["text"], w["count"]) for w in found["without"]],
            [("Contract", 1), ("USD", 1)],
        )
        self.hide(self.partner)
        self.assertFalse(self.asks(query)["without"])

    def test_a_fair_and_what_belongs_to_it(self):
        hotel = self.attach(self.partner, "two nights", "Hotel.pdf")
        other = self.env["res.partner"].create({"name": "Hidden"})
        taxi = self.attach(other, "to the hall", "Taxi.pdf")
        self.hide(other)
        self.run_job()
        self.reads(self.contract, kind="invoice")
        ids = {f: self.line(f).ocost_id for f in (self.contract, hotel, taxi)}
        self.ocost.fairs = [
            {
                "name": "EuroShop 2026",
                "place": "Düsseldorf",
                "since": "2026-02-22",
                "until": "2026-02-26",
                "project": None,
                "documents": [ids[self.contract]],
                "belongs": [
                    {"file_id": ids[f], "file_name": f.name} for f in (hotel, taxi)
                ],
            }
        ]
        [fair] = self.asks("lift")["events"]
        self.assertEqual(fair["name"], "EuroShop 2026")
        self.assertTrue(fair["about"].startswith("Düsseldorf · "), fair["about"])
        self.assertEqual([r["name"] for r in fair["belongs"]], ["Hotel.pdf"])
        # Its name is its own documents', and none of them was found here.
        self.assertFalse(self.asks("nights")["events"])

    def test_how_good_a_match_is(self):
        contract, scan = self.found("lift")
        self.assertEqual((contract["score"], scan["score"]), (0.9, 0.45))
        self.assertEqual(scan["why"], "Means the same")
        self.reads(self.scan, kind="invoice", totals={"gross": 9})
        [first, _second] = self.found("lift 9,00")
        self.assertEqual((first["name"], first["score"]), ("Scan.pdf", 1))
        # The words beside a kind are looked for, not the kind's own.
        said = [
            {"field": "kind", "values": ["invoice"]},
            {"field": "words", "values": ["fair"]},
        ]
        search = self.env["ocost.connection"]
        self.assertEqual(search._left_to_find("fair invoices", said), "fair")

    def test_a_partners_files_before_asking(self):
        self.assertEqual(
            self.names("", partner_id=self.partner.id), ["Scan.pdf", "Contract.pdf"]
        )
        self.assertEqual(self.names(""), [])

    def test_without_ocost_by_name(self):
        with self.ocost_down():
            answer = (
                self.env["ocost.connection"]
                .with_user(self.clerk)
                .search_documents("contr")
            )
        self.assertTrue(answer["offline"])
        self.assertEqual([r["name"] for r in answer["results"]], ["Contract.pdf"])

    def test_records_by_name(self):
        found = self.env["ocost.connection"].with_user(self.clerk)
        names = [r["name"] for r in found.search_records("Aufzug West")]
        self.assertIn("Aufzug West KG", names)

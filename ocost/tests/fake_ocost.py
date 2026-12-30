"""A small Ocost for the tests and the demo: the contract's calls, answered
from memory over real HTTP. No model, no network: what a file says is what
`pages` was told, or the text in its bytes."""

import argparse
import hashlib
import json
import pathlib
import re
import threading
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

# What a file's document says of itself beside its card.
ASKED = ("project", "site", "cost_center", "uploader", "origin", "format")
ALIKE = [
    {"lift", "lifts", "elevator", "aufzug", "fahrstuhl", "personenaufzug"},
    {"maintenance", "wartung", "service", "instandhaltung"},
    {"cement", "zement"},
    {"notice", "kündigung", "frist", "kündigungsfrist"},
    {"warehouse", "lager"},
]
READS = (b"%PDF", b"\xff\xd8\xff", b"\x89PNG", b"II*\0", b"MM\0*", b"PK\x03\x04")
READS += (b"\xd0\xcf\x11\xe0", b"<?xml", b"RIFF")

CLOSED = ("people", "private", "bank", "unread")
Json = dict[str, Any]
Answer = tuple[int, Json | bytes]
Query = dict[str, list[str]]

KINDS = [
    "bill",
    "refund",
    "customer_invoice",
    "purchase_order",
    "sales_order",
    "receipt",
    "delivery",
    "partner",
    "product",
    "project",
    "task",
    "document",
    "expense",
    "other",
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# The few words of a sentence it reads by itself, for the demo.
INVOICES = {"field": "kind", "values": ["invoice", "tax_invoice"]}
DOLLARS = {"field": "currency", "values": ["USD"]}
EUROS = {"field": "currency", "values": ["EUR"]}
SAYS: dict[str, Json] = {
    **dict.fromkeys(("invoices", "rechnungen"), INVOICES),
    **dict.fromkeys(("dollar", "dollars"), DOLLARS),
    **dict.fromkeys(("euro", "euros"), EUROS),
}


class Refusal(Exception):
    def __init__(
        self,
        status: int,
        urn: str = "about:blank",
        headers: dict[str, Any] | None = None,
        **body: Any,
    ) -> None:
        super().__init__(status)
        self.status, self.headers = status, headers or {}
        self.body = {"type": urn, "status": status, "title": "No", **body}


class Ocost:
    """What the server holds. One business per connection is enough here."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.base = ""
        self.reset()

    def reset(self) -> None:
        self.devices: dict[str, Json] = {}  # device code: its asking
        self.tokens: dict[str, Json] = {}  # token: connection
        self.files: dict[str, Json] = {}  # id: file
        self.trash: dict[str, Json] = {}
        self.heard: dict[str, int] = {}  # connection: the event it has asked past
        self.events: list[tuple] = []
        self.calls: list[tuple] = []  # (method, path, authorization)
        self.pages: dict[
            str, list[str]
        ] = {}  # sha256: [text per page], as OCR would read a scan
        self.documents: dict[str, Json] = {}  # sha256: what the document says
        # question: what it asks for
        self.choices: Json = {}  # what the filters by an id offer
        self.fairs: list[Json] = []  # those every search is of
        self.sentences: dict[str, list[Json]] = {
            "over 0": [{"field": "gross", "gross_min": 0, "above": True}]
        }
        self.expenses: dict[str, list[Json]] = {}  # file id: whose they are
        self.asked: set[str] = set()  # files Ocost asks about
        self.tells_expenses = True  # An older Ocost says nothing of them.
        self.books_here = False
        self.bank: dict[str, Json] = {}  # an account's ref: it, and its lines
        self.bank_no: str | None = None  # why it takes no payments
        self.matches: dict[str, Json] = {}  # a line's ref: what it was for
        self.plan: Json | None = (
            None  # {included, left, renews_on}; none: an older Ocost
        )
        self.logos: dict[str, Json] = {}  # id: {vat_id, identifiers, png}
        self.fail: Callable[[str, str], None] | None = (
            None  # a function of (method, path) that may raise
        )
        self.open = True  # connecting is
        self.allow = True  # the owner says yes at once
        self.folder: str | None = None
        self.placed: dict[
            str, list[Json]
        ] = {}  # sha256: the folders the demo's files arrive in

    # The owner's side

    def connect(self, token: str, business: str = "Muster Handel GmbH") -> Json:
        # One business for each name: connecting again finds the same files.
        self.tokens[token] = {
            "id": str(uuid.uuid4()),
            "business": {
                "id": str(uuid.uuid5(uuid.NAMESPACE_OID, business)),
                "name": business,
            },
        }
        return self.tokens[token]

    def upload(
        self,
        name: str,
        content: bytes,
        business: str = "Muster Handel GmbH",
        folders: Iterable[Json] = (),
        **document: Any,
    ) -> str:
        """A person's own upload in Ocost, read at once."""
        with self.lock:
            business_id = str(uuid.uuid5(uuid.NAMESPACE_OID, business))
            file = self._store(name, content, business_id, None, "full")
            file.update(person=True, folders=list(folders))
            if document:
                self.documents[file["sha256"]] = document
            self._event("file.created", file)
            return file["id"]

    def delete(self, file_id: str) -> None:
        with self.lock:
            self.trash[file_id] = self.files.pop(file_id)
            self._event("file.deleted", self.trash[file_id])
            self.trash[file_id]["deleted_at"] = len(self.events)

    def restore(self, file_id: str) -> None:
        with self.lock:
            self.files[file_id] = self.trash.pop(file_id)
            held = any(self.files[file_id]["records"].values())
            kind = "file.read" if held else "file.created"
            self._event(kind, self.files[file_id], again=True)

    def change(self, file_id: str, kind: str = "file.moved", **what: Any) -> None:
        """A person moves (folders, project) or renames (name) a file."""
        with self.lock:
            self.files[file_id].update(what)
            self._event(kind, self.files[file_id])

    def spend(self, file_id: str, *expenses: Json, asked: bool = False) -> None:
        """Whose expense a file is, told as a change; none: nobody's."""
        with self.lock:
            self.expenses[file_id] = list(expenses)
            (self.asked.add if asked else self.asked.discard)(file_id)
            self._event("expense.changed", self.files[file_id])

    def mark(self, file_id: str) -> Json:
        if not self.tells_expenses:
            return {}
        said = "asked" if file_id in self.asked else None
        return {"expense": "yes" if self.expenses.get(file_id) else said}

    def rename_folder(self, *path: Json) -> None:
        """The last one of a path has a new name."""
        with self.lock:
            number = len(self.events) + 1
            self.events.append((number, "folder.changed", now(), list(path)))

    def _store(
        self,
        name: str,
        content: bytes,
        business: str,
        connection: str | None,
        reading: str,
    ) -> Json:
        sha256 = hashlib.sha256(content).hexdigest()
        file = {
            "id": str(uuid.uuid4()),
            "name": name,
            "sha256": sha256,
            "content": content,
            "business": business,
            "by": connection,
            "person": False,
            "records": {},
            "reading": reading,
            "status": "read" if reading == "full" else "searchable",
            "created_at": now(),
            "folders": [],
        }
        self.files[file["id"]] = file
        return file

    def _event(self, kind: str, file: Json, again: bool = False) -> None:
        told = {**file, "again": again}
        self.events.append((len(self.events) + 1, kind, now(), told))

    def text(self, file: Json) -> list[str]:
        pages = self.pages.get(file["sha256"])
        if pages is None:
            words = re.findall(rb"[\w\xc3-\xc3\x80-\xbf .,:\-/]{4,}", file["content"])
            pages = [b" ".join(words).decode("utf-8", "ignore")]
        return pages

    # The API's side

    def kind(self, file: Json) -> str | None:
        """Of what Ocost made, only our own invoices have one."""
        document = self.documents.get(file["sha256"], {})
        sold = document.get("direction") == "outgoing" and "kind" in document
        return document.get("kind") if sold or not file.get("made_in_ocost") else None

    def shown(self, file: Json, connection: Json) -> Json:
        kind = self.kind(file)
        full = file["status"] == "read"
        return {
            "id": file["id"],
            "name": file["name"],
            "sha256": file["sha256"],
            "size_bytes": len(file["content"]),
            "content_type": "application/pdf",
            "status": file["status"],
            "reason": file.get("reason"),
            "renews_on": self.plan["renews_on"]
            if self.plan and file.get("reason") == "limit"
            else None,
            "documents": [{"id": file["id"], "kind": kind, "pages": [1]}]
            if full and kind
            else [],
            "records": file["records"].get(connection["id"], []),
            "folders": file["folders"],
            "created_at": file["created_at"],
            "updated_at": file["created_at"],
            **self.mark(file["id"]),
        }

    def of(self, connection: Json, file_id: str) -> Json:
        file = self.files.get(file_id)
        if not file or file["business"] != connection["business"]["id"]:
            raise Refusal(404)
        return file

    def send(self, connection: Json, form: Json) -> Answer:
        content = form["file"][1]
        if len(content) > 25 * 1024 * 1024:
            raise Refusal(413, "urn:ocost:file:too_large")
        if not content.startswith(READS):
            raise Refusal(415, "urn:ocost:file:format")
        records = json.loads(form.get("records") or "[]")
        folders = json.loads(form.get("folders") or "[]")
        self._check(records, folders)
        sha256 = hashlib.sha256(content).hexdigest()
        for file_id, file in list(self.trash.items()):
            same = file["business"] == connection["business"]["id"]
            if same and file["sha256"] == sha256:
                self.files[file_id] = self.trash.pop(file_id)
        for file in self.files.values():
            same = file["business"] == connection["business"]["id"]
            if same and file["sha256"] == sha256:
                before = file["records"].get(connection["id"], [])
                refs = {r["ref"] for r in records}
                kept = [r for r in before if r["ref"] not in refs]
                file["records"][connection["id"]] = (kept + records)[:20]
                return 200, self.shown(file, connection)
        file = self._store(
            form.get("name") or form["file"][0],
            content,
            connection["business"]["id"],
            connection["id"],
            form.get("reading") or "full",
        )
        file["records"][connection["id"]] = records
        file["said"] = {"records": records, "folders": folders}
        if self.plan and file["status"] == "read":
            if self.plan["left"] <= 0:
                file.update(status="not_read", reason="limit")
            else:
                self.plan["left"] -= 1
        answer = self.shown(file, connection)
        kind = "file.not_read" if file["status"] == "not_read" else "file.read"
        self._event(kind, file)
        return 202, {**answer, "status": "received", "documents": []}

    def _check(self, records: list[Json], folders: list[Json] | None = None) -> None:
        for folder in folders or []:
            if not (folder["ref"] and folder["name"]) or folder.get("id") == "":
                raise Refusal(422)
            if folder.get("id") in CLOSED:
                raise Refusal(422)
        if not isinstance(records, list) or len(records) > 20:
            raise Refusal(422)
        for record in records:
            named = [record, record.get("partner") or record]
            if not all(1 <= len(x[k]) <= 200 for x in named for k in ("ref", "name")):
                raise Refusal(422)
            if record["kind"] not in KINDS:
                raise Refusal(422)

    def set_records(self, connection: Json, file_id: str, body: Json) -> Answer:
        records = body["records"]
        self._check(records, body.get("folders"))
        thrown = self.trash.get(file_id)
        if thrown and thrown["business"] == connection["business"]["id"]:
            heard = self.heard.get(connection["id"], 0) >= thrown.get("deleted_at", 0)
            if body.get("deleted") or not heard:
                return 204, b""
            self.files[file_id] = self.trash.pop(file_id)  # Odoo keeps it
        file = self.of(connection, file_id)
        file["records"][connection["id"]] = records
        file["said"] = body  # all Odoo holds of it, as it said last
        file["name"] = body.get("name") or file["name"]
        if body.get("deleted"):
            self.trash[file_id] = self.files.pop(file_id)
            return 204, b""
        return 200, self.shown(file, connection)

    def list_files(self, connection: Json, query: Query) -> Answer:
        found = [
            f
            for f in self.files.values()
            if f["business"] == connection["business"]["id"]
        ]
        if "hashes" in query:
            hashes = {h for x in query["hashes"] for h in x.split(",")}
            if len(hashes) > 500:
                raise Refusal(422)
            found = [f for f in found if f["sha256"] in hashes]
        return 200, {
            "files": [self.shown(f, connection) for f in found],
            "next_cursor": None,
            "more": False,
        }

    def feed(self, connection: Json, after: str, limit: int) -> Answer:
        if after and after.startswith("old"):
            raise Refusal(410, "urn:ocost:events:gone")
        at, events = int(after or 0), []
        self.heard[connection["id"]] = at
        for number, kind, when, file in self.events[at:]:
            at = number
            if kind == "folder.changed":
                events.append(
                    {
                        "id": str(number),
                        "type": kind,
                        "at": when,
                        "file": None,
                        "folders": file,
                    }
                )
                continue
            mine = file["business"] == connection["business"]["id"]
            records = file["records"].get(connection["id"], [])
            told = (
                kind != "file.created"
                or file["by"] != connection["id"]
                or file["again"]
            )
            if not mine or not told or (kind == "file.read" and not records):
                continue
            shown = self.shown(file, connection)
            events.append(
                {
                    "id": str(number),
                    "type": kind,
                    "at": when,
                    "file": {
                        "id": shown["id"],
                        "name": shown["name"],
                        "content_hash": shown["sha256"],
                        "status": shown["status"],
                        "reason": shown["reason"],
                        "kind": self.kind(file),
                        "records": records,
                        "folders": file["folders"],
                        "made_in_ocost": file.get("made_in_ocost", False),
                        **self.mark(file["id"]),
                    },
                }
            )
            if len(events) >= limit:
                break
        return 200, {
            "events": events,
            "cursor": str(at),
            "more": at < len(self.events),
        }

    def document(self, connection: Json, file_id: str) -> Answer:
        file = self.of(connection, file_id)
        stored = file.get("made_in_ocost") and not self.kind(file)
        if stored or any(f["kind"] in CLOSED for f in file["folders"]):
            raise Refusal(403, "urn:ocost:file:marked")
        document = self.documents.get(file["sha256"])
        if document is None:
            raise Refusal(404)
        return 200, {
            "schema": "ocost.document.v1",
            "id": file["id"],
            "file_id": file["id"],
            "sources": {},
            "belongs_to": [],
            **document,
        }

    def spent(self, connection: Json, file_id: str) -> Answer:
        self.of(connection, file_id)
        if self.books_here:
            raise Refusal(403, "urn:ocost:books:here")
        return 200, {"expenses": self.expenses.get(file_id, [])}

    def set_bank_lines(self, body: Json) -> Answer:
        if self.bank_no:
            raise Refusal(409, self.bank_no)
        if len(body["lines"]) > 100 or len(body["gone"]) > 100:
            raise Refusal(422)
        held = self.bank.setdefault(body["account"]["ref"], {"lines": {}})
        held["account"] = body["account"]
        held["lines"] |= {line["ref"]: line for line in body["lines"]}
        for ref in body["gone"]:
            held["lines"].pop(ref, None)
        return 204, b""

    def bank_matches(self, refs: list[str]) -> Answer:
        """What was told of lines it has that aren't matched."""
        if len(refs) > 50:
            raise Refusal(422)
        lines = {
            ref: x for one in self.bank.values() for ref, x in one["lines"].items()
        }
        said = []
        for ref in refs:
            if ref in lines and not lines[ref]["matched"]:
                none: Json = {"sure": False, "learned": False, "documents": []}
                said.append({"line": ref, **none, **self.matches.get(ref, {})})
        return 200, {"matches": said}

    def paper(self, file_id: str, **fits: Any) -> Json:
        """A document as `bank_matches` answers it."""
        document = self.documents[self.files[file_id]["sha256"]]
        return {
            "file_id": file_id,
            "document_id": file_id,
            "kind": document["kind"],
            "number": document["number"],
            "seller": document["seller"]["name"],
            "issue_date": document["issue_date"],
            "currency": document["currency"],
            "gross": document["totals"]["gross"],
            "amount": None,
            "named": False,
            "payee": False,
            **fits,
        }

    def understood(self, query: Query) -> list[Json] | None:
        """What it reads in a sentence it was told of, what is `off` aside."""
        if "read" not in query:
            return None
        asked = query["q"][0]
        parts = self.sentences.get(asked) or [
            SAYS[w] for w in re.findall(r"\w+", asked.lower()) if w in SAYS
        ]
        # A kind alone is a word to look for.
        parts = [] if [p["field"] for p in parts] == ["kind"] else parts
        return [p for p in parts if p["field"] not in query.get("off", [])]

    def says(self, part: Json, document: Json) -> bool:
        """Whether a document is what the sentence asks for."""
        if part["field"] == "kind":
            return document.get("kind") in part["values"]
        if part["field"] == "currency":
            held = document.get("currency") in part["values"]
            return held != bool(part.get("excluded"))
        if part["field"] == "gross":
            gross = document.get("totals", {}).get("gross", 0)
            return gross > part["gross_min"]
        if part["field"] == "account":
            return (document.get("account") or "").endswith(part["values"][0])
        if part["field"] == "issued":
            return part["since"] <= document.get("issue_date", "") <= part["until"]
        return True

    def search(self, connection: Json, query: Query) -> Answer:
        parts = self.understood(query)
        words = re.findall(r"\w+", query.get("q", [""])[0].lower())
        filters = set(query) - {"q", "read", "off", "limit", "offset"}
        if not words and not filters:
            raise Refusal(422)
        exact, meant = [], []
        for file in self.files.values():
            if file["business"] != connection["business"]["id"]:
                continue
            document = self.documents.get(file["sha256"], {})
            if file["status"] != "read":
                document = {}
            if filters and not document:
                continue
            if "kind" in query and document.get("kind") not in query["kind"]:
                continue
            # Of a file it only made searchable it knows nothing to fit.
            fits = document and all(self.says(p, document) for p in parts or [])
            if parts and not fits:
                continue
            seller = document.get("seller") or {}
            if "account" in query and not self.says(
                {"field": "account", "values": query["account"]}, document
            ):
                continue
            if "vat_id" in query and seller.get("vat_id") != query["vat_id"][0]:
                continue
            if "party" in query and seller.get("name") != query["party"][0]:
                continue
            day = document.get("issue_date") or ""
            if "since" in query and day < query["since"][0]:
                continue
            if "until" in query and (not day or day > query["until"][0]):
                continue
            if any(
                key in query and document.get(key) != query[key][0]
                for key in ("currency", "direction", *ASKED)
            ):
                continue
            if "country" in query and seller.get("country") not in query["country"]:
                continue
            due = document.get("due_date") or ""
            if "due_since" in query and due < query["due_since"][0]:
                continue
            gross = (document.get("totals") or {}).get("gross")
            low, high = (query.get(f"gross_{end}", [None])[0] for end in ("min", "max"))
            if (low or high) and (
                gross is None
                or gross < float(low or gross)
                or gross > float(high or gross)
            ):
                continue
            passages: list[Json] = []
            for page, text in enumerate(self.text(file), 1):
                marks, means = [], False
                for word in words:
                    marks += [
                        [m.start(), m.end()]
                        for m in re.finditer(re.escape(word), text.lower())
                    ]
                    near = next((a for a in ALIKE if word in a), set())
                    means |= any(w in text.lower() for w in near)
                if marks or means:
                    marks = sorted(marks)
                    start = max(0, marks[0][0] - 40) if marks else 0
                    cut = text[start : start + 160]
                    passages.append(
                        {
                            "page": page,
                            "text": cut,
                            "highlights": [
                                [a - start, b - start]
                                for a, b in marks
                                if b - start <= len(cut)
                            ],
                            "found_by": "words" if marks else "meaning",
                        }
                    )
            if passages or parts or not words:
                passages.sort(key=lambda p: -len(p["highlights"]))
                hit = {
                    "file_id": file["id"],
                    "file_name": file["name"],
                    "content_hash": file["sha256"],
                    "records": file["records"].get(connection["id"], []),
                    "document_id": file["id"] if document else None,
                    "kind": document.get("kind"),
                    "number": document.get("number"),
                    "seller": seller.get("name"),
                    "buyer": (document.get("buyer") or {}).get("name"),
                    "issue_date": document.get("issue_date"),
                    "gross": (document.get("totals") or {}).get("gross"),
                    "currency": document.get("currency"),
                    "account": document.get("account"),
                    "pages": [1],
                    "passages": passages[:5],
                    "facts": [],
                }
                by_words = not passages or passages[0]["found_by"] == "words"
                if words:
                    hit |= {
                        "score": 0.9 if by_words else 0.45,
                        "why": "text" if by_words else "meaning",
                    }
                by_words = parts or by_words
                (exact if by_words else meant).append(hit)
        found = exact + meant
        limit, offset = int(query["limit"][0]), int(query.get("offset", ["0"])[0])
        if limit > 50 or offset > 250:
            raise Refusal(422)
        return 200, {
            "results": found[offset : offset + limit],
            "total": len(found),
            "truncated": False,
            "meaning": "available",
            "understood": parts,
            "without": []
            if found
            else [{"field": part["field"], "total": 99} for part in parts or []],
            "events": [] if offset else self.fairs,
        }

    # Connecting

    def _opened(self) -> None:
        if not self.open:
            said = "Connecting opens soon."
            raise Refusal(403, error="not_open_yet", error_description=said)

    def device(self, body: Json) -> Answer:
        self._opened()
        if body.get("client") != "odoo" or not body.get("instance", {}).get("id"):
            raise Refusal(422)
        code = uuid.uuid4().hex
        self.devices[code] = {"instance": body["instance"], "allowed": self.allow}
        return 200, {
            "device_code": code,
            "user_code": "WDJB-MJHT",
            "verification_uri": f"{self.base}/connect",
            "verification_uri_complete": f"{self.base}/connect?code=WDJB-MJHT",
            "expires_in": 900,
            "interval": 1,
        }

    def token(self, form: dict[str, str]) -> Answer:
        self._opened()
        asked = self.devices.get(form.get("device_code"))
        if not asked:
            raise Refusal(400, error="expired_token")
        if asked["allowed"] is None:
            raise Refusal(400, error="access_denied")
        if not asked["allowed"]:
            raise Refusal(400, error="authorization_pending")
        del self.devices[form["device_code"]]
        token = f"ocost_sk_{uuid.uuid4().hex}"
        connection = self.connect(token)
        return 200, {
            "access_token": token,
            "token_type": "Bearer",
            "scope": "documents:write documents:read search:read sync",
            "business": connection["business"],
            "connection_id": connection["id"],
        }

    def answer(self, method: str, url: str, headers: Message, body: bytes) -> Answer:
        parts = urlsplit(url)
        path, query = parts.path, parse_qs(parts.query)
        with self.lock:
            self.calls.append((method, path, headers.get("Authorization")))
            if self.fail:
                self.fail(method, path)
            if path == "/connect":
                return 200, b"<h1>Ocost</h1>"
            if path == "/arrive" and self.folder:  # the demo's button
                name = query["name"][0].rsplit("/", 1)[-1]
                content = pathlib.Path(self.folder, name).read_bytes()
                sha256 = hashlib.sha256(content).hexdigest()
                self.upload(name, content, folders=self.placed.get(sha256, []))
                return 200, {}
            if path == "/oauth/device":
                return self.device(json.loads(body))
            if path == "/oauth/token":
                return self.token({k: v[0] for k, v in parse_qs(body.decode()).items()})
            token = (headers.get("Authorization") or "").removeprefix("Bearer ")
            connection = self.tokens.get(token)
            if not connection:
                raise Refusal(401, "urn:ocost:key:invalid")
            step = path.removeprefix("/public/v1/").split("/")
            match (method, *step):
                case ("POST", "files"):
                    return self.send(connection, form_of(headers, body))
                case ("GET", "files"):
                    return self.list_files(connection, query)
                case ("GET", "files", file_id):
                    return 200, self.shown(self.of(connection, file_id), connection)
                case ("GET", "files", file_id, "content"):
                    return 200, self.of(connection, file_id)["content"]
                case ("GET", "files", file_id, "document"):
                    return self.document(connection, file_id)
                case ("GET", "files", file_id, "expenses") if self.tells_expenses:
                    return self.spent(connection, file_id)
                case ("PUT", "files", file_id, "records"):
                    return self.set_records(connection, file_id, json.loads(body))
                case ("PUT", "bank", "lines"):
                    return self.set_bank_lines(json.loads(body))
                case ("DELETE", "bank", "accounts", ref):
                    self.bank.pop(unquote(ref), None)
                    return 204, b""
                case ("GET", "bank", "matches"):
                    return self.bank_matches(query["line"])
                case ("GET", "companies", "logos"):
                    said = ("vat_id", "identifiers")
                    logos = self.logos.items()
                    return 200, {
                        "logos": [
                            {"id": i, **{k: x.get(k) for k in said}} for i, x in logos
                        ]
                    }
                case ("GET", "companies", "logos", logo) if logo in self.logos:
                    return 200, self.logos[logo]["png"]
                case ("GET", "allowance") if self.plan:
                    return 200, self.plan
                case ("GET", "events"):
                    after = query.get("after", [""])[0]
                    return self.feed(connection, after, int(query["limit"][0]))
                case ("GET", "search", "choices"):
                    return 200, self.choices
                case ("GET", "search"):
                    return self.search(connection, query)
        raise Refusal(404)


def form_of(headers: Message, body: bytes) -> Json:
    """A multipart body's fields; the file as (name, bytes)."""
    head = f"Content-Type: {headers['Content-Type']}\r\n\r\n".encode()
    form: Json = {}
    for part in BytesParser(policy=HTTP).parsebytes(head + body).iter_parts():
        name = str(part.get_param("name", header="content-disposition"))
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes):
            raise Refusal(400)
        filename = part.get_filename()
        form[name] = (filename, data) if name == "file" else data.decode()
    return form


def handler_of(ocost: Ocost) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            """Not a line for each request in the tests' output."""

        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            headers = {}
            try:
                status, answer = ocost.answer(
                    self.command, self.path, self.headers, body
                )
            except Refusal as e:
                status, answer, headers = e.status, e.body, e.headers
            plain = isinstance(answer, bytes)
            data = answer if plain else json.dumps(answer).encode()
            self.send_response(status)
            kind = "application/octet-stream" if plain else "application/json"
            if self.path.startswith("/connect"):
                kind = "text/html"
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            for name, value in headers.items():
                self.send_header(name, quote(str(value)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _answer

    return Handler


def serve(port: int = 0, host: str = "127.0.0.1") -> tuple[Ocost, ThreadingHTTPServer]:
    """Starts one in a thread: (what it holds, its server)."""
    ocost = Ocost()
    server = ThreadingHTTPServer((host, port), handler_of(ocost))
    server.daemon_threads = True
    ocost.base = f"http://{host}:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return ocost, server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--base", help="its address for a browser")
    parser.add_argument("--arrives", help="a folder `/arrive?name=` takes from")
    parser.add_argument("--texts", help="JSON: {sha256: {pages, document}}")
    args = parser.parse_args()
    held, running = serve(args.port, args.host)
    held.base, held.folder = args.base or held.base, args.arrives
    today = datetime.now(timezone.utc).date()
    renews = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    held.plan = {"included": 200, "left": 180, "renews_on": renews.isoformat()}
    if args.texts:
        texts = json.loads(pathlib.Path(args.texts).read_text("utf-8"))
        for sha, said in texts.items():
            held.pages[sha] = said["pages"]
            held.placed[sha] = said.get("folders", [])
            if said.get("document"):
                held.documents[sha] = said["document"]
    threading.Event().wait()

"""Ocost's public API, called from Odoo. Every request goes out from here.

The token is sent in a header and nowhere else: no message, exception or log
line of this file holds it, a question or a file's name.
"""

import json
import os
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import requests

from odoo.tools import config

SERVER = "https://api.ocost.io"
READ_TIMEOUT = 30
UPLOAD_TIMEOUT = 120
SEARCH_TIMEOUT = 8
HASHES = 100
MAX_BYTES = 25 * 1024 * 1024
API = "/public/v1"
READING = "urn:ocost:file:reading"
KEPT = "urn:ocost:file:kept"
BOOKS = "urn:ocost:books:here"  # Ocost keeps the books, and pays its people back.
NOT_OPEN = "not_open_yet"  # Connecting isn't open to anybody yet.
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


Json = dict[str, Any]  # An answer of Ocost's, as the contract has it.
Kind = Literal["offline", "busy", "server", "revoked", "waits", "refused", "copy"]


class OcostError(Exception):
    """A call that didn't work. `kind` is what the caller decides by:

    offline  no answer          busy    asked too often, `retry_after` seconds
    server   Ocost's own fault  revoked the connection doesn't hold any more
    waits    Ocost is still reading the file: ask again
    refused  it won't be taken, `status` and `urn` say why
    copy     this database isn't the one that was connected: nothing was asked
    """

    def __init__(
        self,
        kind: Kind,
        status: int | None = None,
        urn: str = "",
        retry_after: int = 60,
        error: str = "",
    ) -> None:
        super().__init__(f"Ocost: {kind} {status or ''} {urn or error}".strip())
        self.kind = kind
        self.status = status
        self.urn = urn
        self.retry_after = retry_after
        self.error = error


def server() -> str:
    """Ocost's address: fixed, but on a developer's Odoo (`--dev`) or in a
    test, where `OCOST_SERVER` may name another."""
    if config["dev_mode"] or config["test_enable"]:
        return os.environ.get("OCOST_SERVER", SERVER).rstrip("/")
    return SERVER


def is_ours(url: str) -> bool:
    """Whether a page the server names may be opened in the browser."""
    host = urlsplit(url).hostname or ""
    if server() != SERVER:
        return host in (urlsplit(server()).hostname, "localhost")
    return url.startswith("https://") and (
        host == "ocost.io" or host.endswith(".ocost.io")
    )


def _retry_after(response: requests.Response) -> int:
    value = response.headers.get("Retry-After", "")
    return min(int(value), 3600) if value.isdigit() else 60


def _why(response: requests.Response) -> OcostError:
    """What a refusal says, sorted by what the caller does about it."""
    status = response.status_code
    try:
        problem = response.json()
    except ValueError:  # A proxy's page, say: its status has to do.
        problem = {}
    if not isinstance(problem, dict):
        problem = {}
    urn, error = str(problem.get("type") or ""), str(problem.get("error") or "")
    if status == 429 or (status == 503 and "Retry-After" in response.headers):
        return OcostError("busy", status, urn, _retry_after(response))
    if status == 401:
        return OcostError("revoked", status, urn, error=error)
    if urn == READING:
        return OcostError("waits", status, urn)
    if status >= 500 or status < 400:
        return OcostError("server", status, urn)
    return OcostError("refused", status, urn, error=error)


class Client:
    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def ask(
        self, method: str, path: str, *, timeout: int = READ_TIMEOUT, **kw: Any
    ) -> requests.Response:
        """One request; whatever isn't an answer is an `OcostError`."""
        headers = {"User-Agent": "ocost-odoo"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            response = requests.request(
                method,
                server() + path,
                headers=headers,
                timeout=timeout,
                # A redirect would carry the token to an address nobody named.
                allow_redirects=False,
                **kw,
            )
        except requests.RequestException:
            # Its text may hold the address with the question in it.
            raise OcostError("offline") from None
        if response.status_code >= 300:
            raise _why(response)
        return response

    def call(self, method: str, path: str, **kw: Any) -> Json:
        response = self.ask(method, path, **kw)
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise OcostError("server", response.status_code) from None

    # Connecting (RFC 8628)

    def device(self, version: str | None, instance: dict[str, str]) -> Json:
        return self.call(
            "POST",
            "/oauth/device",
            json={"client": "odoo", "client_version": version, "instance": instance},
        )

    def token(self, device_code: str) -> Json:
        return self.call(
            "POST",
            "/oauth/token",
            data={"grant_type": DEVICE_GRANT, "device_code": device_code},
        )

    # Files

    def send_file(
        self,
        name: str,
        content: bytes,
        mimetype: str | None,
        records: list[Json],
        folders: list[Json],
        reading: str,
    ) -> Json:
        return self.call(
            "POST",
            f"{API}/files",
            files={"file": (name, content, mimetype or "application/octet-stream")},
            data={
                "name": name[:255],
                "records": json.dumps(records),
                "folders": json.dumps(folders),
                "reading": reading,
            },
            timeout=UPLOAD_TIMEOUT,
        )

    def set_records(self, file_id: str, records: list[Json], **about: Any) -> Json:
        """All that Odoo holds of a file: those records and no others, its
        `name` and `folders`, or that it was `deleted` here."""
        return self.call(
            "PUT", f"{API}/files/{file_id}/records", json={"records": records, **about}
        )

    def document(self, file_id: str) -> Json:
        return self.call("GET", f"{API}/files/{file_id}/document")

    def expenses(self, file_id: str) -> list[Json]:
        """What people paid with their own money of a file, all as it stands."""
        found = self.call("GET", f"{API}/files/{file_id}/expenses")
        return found.get("expenses") or []

    def content(self, file_id: str) -> bytes:
        path = f"{API}/files/{file_id}/content"
        return self.ask("GET", path, timeout=UPLOAD_TIMEOUT).content

    def logos(self) -> list[Json]:
        """The logos of the companies in our documents: {id, vat_id, identifiers}."""
        return self.call("GET", f"{API}/companies/logos").get("logos") or []

    def logo(self, logo_id: str) -> bytes:
        return self.ask("GET", f"{API}/companies/logos/{logo_id}").content

    def allowance(self) -> Json:
        """The documents of the plan: {included, left, renews_on}."""
        return self.call("GET", f"{API}/allowance")

    def known(self, hashes: list[str]) -> dict[str, Json]:
        """Which of these SHA-256 Ocost has: {hash: file}. Asked in parts: 500
        in one address are 32 KB, more than many a proxy lets through."""
        known: dict[str, Json] = {}
        for start in range(0, len(hashes), HASHES):
            asked = ",".join(hashes[start : start + HASHES])
            found = self.call("GET", f"{API}/files", params={"hashes": asked})
            known |= {f["sha256"]: f for f in found.get("files", [])}
        return known

    def changed_files(self, since: str | None, cursor: str | None = None) -> Json:
        params = {"cursor": cursor} if cursor else {}
        if since and not cursor:
            params["updated_since"] = since
        return self.call("GET", f"{API}/files", params={**params, "limit": 100})

    def events(self, after: str | None) -> Json:
        params = {"limit": 100, **({"after": after} if after else {})}
        return self.call("GET", f"{API}/events", params=params)

    def search(self, params: dict[str, Any]) -> Json:
        return self.call("GET", f"{API}/search", params=params, timeout=SEARCH_TIMEOUT)

    def search_choices(self) -> Json:
        return self.call("GET", f"{API}/search/choices", timeout=SEARCH_TIMEOUT)

    # The bank: Odoo's payments, and what Ocost thinks they were for

    def set_bank_lines(self, account: Json, lines: list[Json], gone: list[str]) -> None:
        body = {"account": account, "lines": lines, "gone": gone}
        self.call("PUT", f"{API}/bank/lines", json=body)

    def forget_bank_account(self, ref: str) -> None:
        self.call("DELETE", f"{API}/bank/accounts/{quote(ref, safe='')}")

    def bank_matches(self, refs: list[str]) -> list[Json]:
        found = self.call(
            "GET",
            f"{API}/bank/matches",
            params={"line": refs},
            timeout=SEARCH_TIMEOUT,
        )
        return found.get("matches") or []

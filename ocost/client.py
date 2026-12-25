"""Ocost's public API, called from Odoo. Every request goes out from here.

The token is sent in a header and nowhere else: no message, exception or log
line of this file holds it, a question or a file's name.
"""

import json
import os
from urllib.parse import urlsplit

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
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class OcostError(Exception):
    """A call that didn't work. `kind` is what the caller decides by:

    offline  no answer          busy    asked too often, `retry_after` seconds
    server   Ocost's own fault  revoked the connection doesn't hold any more
    waits    Ocost is still reading the file: ask again
    refused  it won't be taken, `status` and `urn` say why
    """

    def __init__(self, kind, status=None, urn="", retry_after=60, error=""):
        super().__init__(f"Ocost: {kind} {status or ''} {urn or error}".strip())
        self.kind = kind
        self.status = status
        self.urn = urn
        self.retry_after = retry_after
        self.error = error


def server():
    """Ocost's address: fixed, but on a developer's Odoo (`--dev`) or in a
    test, where `OCOST_SERVER` may name another."""
    if config["dev_mode"] or config["test_enable"]:
        return os.environ.get("OCOST_SERVER", SERVER).rstrip("/")
    return SERVER


def is_ours(url):
    """Whether a page the server names may be opened in the browser."""
    host = urlsplit(url).hostname or ""
    if server() != SERVER:
        return host in (urlsplit(server()).hostname, "localhost")
    return url.startswith("https://") and (
        host == "ocost.io" or host.endswith(".ocost.io")
    )


def _retry_after(response):
    value = response.headers.get("Retry-After", "")
    return min(int(value), 3600) if value.isdigit() else 60


class Client:
    def __init__(self, token=None):
        self._token = token

    def call(self, method, path, *, timeout=READ_TIMEOUT, raw=False, **kw):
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
        status = response.status_code
        if status < 300:
            if raw:
                return response.content
            if status == 204 or not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                raise OcostError("server", status) from None
        try:
            problem = response.json()
        except ValueError:
            problem = {}
        if not isinstance(problem, dict):
            problem = {}
        urn, error = str(problem.get("type") or ""), str(problem.get("error") or "")
        if status == 429 or (status == 503 and "Retry-After" in response.headers):
            raise OcostError("busy", status, urn, _retry_after(response))
        if status == 401:
            raise OcostError("revoked", status, urn, error=error)
        if urn == READING:
            raise OcostError("waits", status, urn)
        if status >= 500 or status < 400:
            raise OcostError("server", status, urn)
        raise OcostError("refused", status, urn, error=error)

    # Connecting (RFC 8628)

    def device(self, version, instance):
        return self.call(
            "POST",
            "/oauth/device",
            json={"client": "odoo", "client_version": version, "instance": instance},
        )

    def token(self, device_code):
        return self.call(
            "POST",
            "/oauth/token",
            data={"grant_type": DEVICE_GRANT, "device_code": device_code},
        )

    # Files

    def send_file(self, name, content, mimetype, records, folders, reading):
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

    def set_records(self, file_id, records, **about):
        """All that Odoo holds of a file: those records and no others, its
        `name` and `folders`, or that it was `deleted` here."""
        return self.call(
            "PUT", f"{API}/files/{file_id}/records", json={"records": records, **about}
        )

    def document(self, file_id):
        return self.call("GET", f"{API}/files/{file_id}/document")

    def content(self, file_id):
        return self.call(
            "GET", f"{API}/files/{file_id}/content", raw=True, timeout=UPLOAD_TIMEOUT
        )

    def allowance(self):
        """The documents of the plan: {included, left, renews_on}."""
        return self.call("GET", f"{API}/allowance")

    def known(self, hashes):
        """Which of these SHA-256 Ocost has: {hash: file}. Asked in parts: 500
        in one address are 32 KB, more than many a proxy lets through."""
        known = {}
        for start in range(0, len(hashes), HASHES):
            asked = ",".join(hashes[start : start + HASHES])
            found = self.call("GET", f"{API}/files", params={"hashes": asked})
            known |= {f["sha256"]: f for f in found.get("files", [])}
        return known

    def changed_files(self, since, cursor=None):
        params = {"cursor": cursor} if cursor else {}
        if since and not cursor:
            params["updated_since"] = since
        return self.call("GET", f"{API}/files", params={**params, "limit": 100})

    def events(self, after):
        params = {"limit": 100, **({"after": after} if after else {})}
        return self.call("GET", f"{API}/events", params=params)

    def search(self, params):
        return self.call("GET", f"{API}/search", params=params, timeout=SEARCH_TIMEOUT)

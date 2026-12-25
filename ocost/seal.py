"""The connection's key, as Odoo keeps it: sealed with a secret that lies in
the server's data folder and not in the database. A dump of the database alone
opens nothing."""

import base64
import contextlib
import hashlib
import os
import pathlib
import tempfile

from cryptography.fernet import Fernet, InvalidToken

from odoo.api import Environment
from odoo.tools import config

from .client import OcostError


def _secret(env: Environment) -> bytes:
    if env["ir.attachment"]._storage() != "file":
        # Without files in the data folder it may be gone at each restart: the
        # database's own secret has to do.
        secret = env["ir.config_parameter"].sudo().get_param("database.secret")
        return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    path = pathlib.Path(config["data_dir"]) / "ocost_server"
    if not path.exists():
        # Written whole beside it, then put in place: several workers may start
        # at once, and none may read it half written.
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name) as own:
            own.write(Fernet.generate_key())
            own.flush()
            os.fsync(own.fileno())
            with contextlib.suppress(FileExistsError):
                os.link(own.name, path)
    return path.read_bytes()


def server_mark(env: Environment) -> str:
    """Says which server this is, and nothing of its secret."""
    return hashlib.sha256(b"mark" + _secret(env)).hexdigest()


def seal(env: Environment, value: str) -> str:
    return Fernet(_secret(env)).encrypt(value.encode()).decode()


def unseal(env: Environment, sealed: str) -> str:
    try:
        return Fernet(_secret(env)).decrypt(sealed.encode()).decode()
    except InvalidToken:
        raise OcostError("copy") from None  # sealed on another server

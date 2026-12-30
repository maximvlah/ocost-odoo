from typing import Any

from odoo.api import SUPERUSER_ID, Environment


def migrate(cr, _version):
    """Invoices written in Ocost say what they are now: what came before, without
    a kind, is asked once more."""
    rows: Any = Environment(cr, SUPERUSER_ID, {})["ocost.file"]
    came = [("old", "=", True), ("kind", "=", False), ("state", "=", "filed")]
    rows.search(came)._ask_for_drafts()

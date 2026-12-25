from . import models


def uninstall_hook(env):
    """Files Ocost brought that hung on this module's own list stay in Odoo,
    where an administrator finds them among the attachments."""
    env["ir.attachment"].search([("res_model", "=", "ocost.file")]).write(
        {"res_model": False, "res_id": 0}
    )

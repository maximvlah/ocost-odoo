from odoo import fields, models

SLICE = 10  # Seconds of one go: Odoo starts a job up to ten times in a row.


class IrCron(models.Model):
    _inherit = "ir.cron"

    def _commit_progress(
        self,
        processed: int = 0,
        *,
        remaining: int | None = None,
        deactivate: bool = False,
    ) -> float:
        """Odoo 19's own, for Odoo 18: commits, says how far the job is and
        returns the seconds it has left. Outside of a job it only commits."""
        # sudo: how far the job is, which only administrators may read.
        progress = (
            self.env["ir.cron.progress"]
            .sudo()
            .browse(self.env.context.get("ir_cron_progress_id"))
        )
        if not progress:
            self.env.cr.commit()  # pylint: disable=invalid-commit
            return float("inf")
        if remaining is None:
            remaining = max(progress.remaining - processed, 0)
        vals = {"done": progress.done + processed, "remaining": remaining}
        progress.write(vals | ({"deactivate": True} if deactivate else {}))
        self.env.cr.commit()  # pylint: disable=invalid-commit
        took = fields.Datetime.now() - progress.create_date
        return max(SLICE - took.total_seconds(), 0)

from odoo import fields, models
from odoo.tools.binary import BinaryBytes


class ResPartner(models.Model):
    _inherit = "res.partner"

    ocost_logo = fields.Char(
        copy=False,
        help="The logo Ocost gave, and the checksum of the picture it became.",
    )

    def _ocost_picture(self) -> str:
        """The checksum of the picture it has now."""
        # sudo: a field's own attachment is nobody's to read by hand.
        picture = self.env["ir.attachment"].sudo()
        self.flush_recordset(["image_1920"])
        return (
            picture.search(
                [
                    ("res_model", "=", self._name),
                    ("res_field", "=", "image_1920"),
                    ("res_id", "=", self.id),
                ],
                limit=1,
            ).checksum
            or ""
        )

    def _ocost_wants(self, logo_id: str) -> bool:
        """Whether it has no picture yet, or still an older one of Ocost's: what
        a person set, or took away, stays."""
        given, _sep, became = (self.ocost_logo or "").partition(" ")
        if given == logo_id:
            return False
        return self._ocost_picture() == became

    def _ocost_give(self, logo_id: str, png: bytes) -> None:
        self.image_1920 = BinaryBytes(png)
        self.ocost_logo = f"{logo_id} {self._ocost_picture()}"

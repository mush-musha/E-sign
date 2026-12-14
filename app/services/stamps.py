"""Company stamps (official seals).

Each organisation can upload one stamp image. Admins choose which users have stamp access
(User.can_stamp, e.g. the president). When such a user signs a document of their organisation,
the stamp is captured with the signature and drawn overlapping it on every signature field
(or in their block on the signatures page).

The stamp is copied onto the recipient when they sign, so replacing it later never changes
documents that were already signed.
"""
from __future__ import annotations

import io

from sqlalchemy import func

from .. import storage
from ..errors import api_error
from ..extensions import db
from ..models import Client, Recipient, User

MAX_BYTES = 5 * 1024 * 1024
MAX_SIDE = 1000


def process_upload(data: bytes) -> bytes:
    """Check the image, make the paper background transparent, crop to the stamp, return PNG bytes."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data:
        raise api_error("VALIDATION_ERROR", "Choose an image of the stamp.", "stamp")
    if len(data) > MAX_BYTES:
        raise api_error("VALIDATION_ERROR", "The image is larger than 5 MB.", "stamp")
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in ("PNG", "JPEG", "WEBP", "GIF", "BMP"):
            raise api_error("VALIDATION_ERROR", "Use a PNG or JPG image of the stamp.", "stamp")
        img = ImageOps.exif_transpose(img).convert("RGBA")
    except (UnidentifiedImageError, OSError) as exc:
        raise api_error("VALIDATION_ERROR", "That file is not an image. Use a PNG or JPG scan of the stamp.",
                        "stamp") from exc
    img.thumbnail((MAX_SIDE * 2, MAX_SIDE * 2))

    # Paper → transparent: the lighter a pixel, the more transparent; ink stays solid.
    r, g, b, a = img.split()
    light = Image.merge("RGB", (r, g, b)).convert("L")
    lo, hi = 170, 235  # below lo: fully opaque ink; above hi: fully transparent paper
    fade = light.point(lambda v: 255 if v <= lo else 0 if v >= hi else int(255 * (hi - v) / (hi - lo)))
    from PIL import ImageChops

    img.putalpha(ImageChops.multiply(a, fade))

    box = img.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    if not box:
        raise api_error("VALIDATION_ERROR", "No stamp found in the image – it looks blank.", "stamp")
    pad = 6
    img = img.crop((max(box[0] - pad, 0), max(box[1] - pad, 0),
                    min(box[2] + pad, img.width), min(box[3] + pad, img.height)))
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    try:  # stamps have few colours: a palette keeps signed PDFs small
        img.quantize(64, method=Image.Quantize.FASTOCTREE).save(out, "PNG", optimize=False)
    except Exception:  # noqa: BLE001
        out = io.BytesIO()
        img.save(out, "PNG")
    return out.getvalue()


def save_for_org(org: Client, data: bytes) -> None:
    org.stamp_key = storage.save(process_upload(data), "stamps")  # the old file is kept for signed documents


def image(org: Client | None) -> bytes | None:
    return storage.load(org.stamp_key) if org is not None and org.stamp_key else None


def user_for(r: Recipient) -> User | None:
    """The active user with stamp access whose e-mail matches this signer, when the document's
    organisation has a stamp. Org users: only their own organisation; platform super admins: the main one."""
    org = r.document.client
    if r.role != "signer" or not r.email or org is None or not org.stamp_key:
        return None
    u = db.session.query(User).filter(func.lower(User.email) == r.email.strip().lower(),
                                      User.active.is_(True), User.can_stamp.is_(True)).first()
    if u is None:
        return None
    if u.client_id is None:
        return u if org.is_main else None
    return u if u.client_id == org.id else None


def capture(r: Recipient) -> bool:
    """Called when the recipient signs: remember the stamp (and title) used for this document."""
    u = user_for(r)
    if u is None:
        return False
    r.stamp_key = r.document.client.stamp_key
    r.signer_title = u.job_title
    return True


def size_for(img: bytes) -> tuple[int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(img)) as im:
        return im.size

"""QR codes as SVG or PNG (sign links, authenticator set-up)."""
from __future__ import annotations

import io

import qrcode
import qrcode.image.svg


def svg(data: str, box: int = 10) -> bytes:
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=box, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()


def png(data: str, box: int = 10) -> bytes:
    img = qrcode.make(data, box_size=box, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

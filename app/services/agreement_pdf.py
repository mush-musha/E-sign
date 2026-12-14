"""PDF assembly for multi-recipient agreements: signer blocks, signature page,
initials, QR code and the certificate of completion (audit report)."""
from __future__ import annotations

import io
import threading
from datetime import datetime, timezone

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import Color, HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .pdf_text import fmt_dt, t
from .pdf_tools import _qr_image, initials_of

INK = HexColor("#0f172a")
MUTED = HexColor("#64748b")
LINE = HexColor("#e3e6eb")
FILL = Color(0.11, 0.30, 0.85, alpha=0.05)


def _brand(color: str | None):
    try:
        return HexColor(color or "#1d4ed8")
    except ValueError:
        return HexColor("#1d4ed8")


def _fmt(dt: datetime | None) -> str:
    if not dt:
        return "—"
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%d %b %Y %H:%M:%S UTC")


# --------------------------------------------------------------------------- page previews
_PDFIUM = threading.Lock()  # PDFium is not thread-safe; gunicorn runs several threads per worker


def page_count(pdf: bytes) -> int:
    with _PDFIUM:
        doc = pdfium.PdfDocument(pdf)
        try:
            return len(doc)
        finally:
            doc.close()


def render_page_png(pdf: bytes, index: int, width_px: int = 900) -> bytes:
    with _PDFIUM:
        doc = pdfium.PdfDocument(pdf)
        try:
            page = doc[index]
            scale = width_px / page.get_width()
            img = page.render(scale=scale).to_pil().copy()
            page.close()
        finally:
            doc.close()
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------- signer blocks
def _draw_block(c: canvas.Canvas, x: float, y: float, w: float, h: float, block: dict, brand,
                lang: str = "en") -> None:
    """y is the bottom edge (reportlab coordinates)."""
    c.setStrokeColor(brand)
    c.setStrokeAlpha(0.55)
    c.setFillColor(FILL)
    c.setLineWidth(0.8)
    c.roundRect(x, y, w, h, 6, stroke=1, fill=1)
    c.setStrokeAlpha(1)
    sig_h = h * 0.52
    if block["role"] == "approver":
        c.setFillColor(brand)
        c.setFont("Helvetica-Bold", 13)
        c.drawString(x + 10, y + h - sig_h + 6, t("APPROVED", lang))
    elif block.get("image"):
        c.setFillColor(INK)  # reset the translucent box fill, which also applies to images
        c.drawImage(ImageReader(io.BytesIO(block["image"])), x + 8, y + h - sig_h - 2, w * 0.62, sig_h - 4,
                    preserveAspectRatio=True, anchor="sw", mask="auto")
    else:
        c.setFillColor(INK)
        size = 20
        text = block.get("text") or block["name"]
        while c.stringWidth(text, "Times-Italic", size) > w - 20 and size > 10:
            size -= 1
        c.setFont("Times-Italic", size)
        c.drawString(x + 10, y + h - sig_h + 6, text)
    c.setStrokeColor(LINE)
    c.line(x + 8, y + h - sig_h - 4, x + w - 8, y + h - sig_h - 4)
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 8.5)
    name = block["name"][:48] + (f" · {block['title'][:40]}" if block.get("title") else "")
    c.drawString(x + 10, y + h - sig_h - 16, name)
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 6.8)
    c.drawString(x + 10, y + h - sig_h - 26, block["email"][:60])
    label = t("Approved" if block["role"] == "approver" else "Signed", lang)
    c.drawString(x + 10, y + h - sig_h - 35, f"{label} {fmt_dt(block['at'], lang)}")
    c.drawRightString(x + w - 8, y + 5, f"ID {block['ref']}")
    if block.get("stamp"):
        from .stamps import size_for

        iw, ih = size_for(block["stamp"])
        sh = h * 0.78
        sw = min(sh * iw / ih, w * 0.48)
        sh = sw * ih / iw
        c.saveState()
        c.setFillAlpha(0.88)
        c.drawImage(ImageReader(io.BytesIO(block["stamp"])), x + w - sw - 10, y + (h - sh) / 2 + 4, sw, sh, mask="auto")
        c.restoreState()


def assemble(
    original: bytes,
    *,
    title: str,
    document_id: str,
    verify_url: str,
    brand_color: str | None,
    blocks: list[dict],
    initials: bool,
    audit: dict,
    stamps: list[dict] | None = None,
    lang: str = "en",
    footer_note: str | None = None,
) -> bytes:
    """blocks: [{name, email, role, at, image|None, text|None, ref, placement|None, on_page: bool}]
    stamps: field values placed in the editor, see services.fields.stamps()."""
    brand = _brand(brand_color)
    reader = PdfReader(io.BytesIO(original))
    writer = PdfWriter(clone_from=reader)
    count = len(writer.pages)

    placed: dict[int, list[dict]] = {}
    loose: list[dict] = []
    by_page: dict[int, list[dict]] = {}
    for st in stamps or []:
        idx = int(st["page"]) - 1
        if 0 <= idx < count:
            by_page.setdefault(idx, []).append(st)
    for b in blocks:
        if b.get("on_page"):  # signed in fields on the pages: no block on the signature page
            continue
        p = b.get("placement")
        if p and p.get("page") is not None:
            n = int(p["page"])
            idx = n - 1 if n > 0 else count + n
            if 0 <= idx < count:
                placed.setdefault(idx, []).append(b)
                continue
        loose.append(b)

    signer_initials = [initials_of(b["name"]) for b in blocks if b["role"] == "signer"]
    for idx, page in enumerate(writer.pages):
        items = placed.get(idx, [])
        marks = by_page.get(idx, [])
        if not items and not marks and not (initials and signer_initials):
            continue
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(w, h))
        for st in sorted(marks, key=lambda m: m["type"] == "seal"):  # stamps on top of signatures
            _draw_stamp(c, st, w, h)
        for b in items:
            p = b["placement"]
            bw, bh = float(p.get("width", 200)), float(p.get("height", 86))
            _draw_block(c, float(p.get("x", 36)), h - float(p.get("y", h - 140)) - bh, bw, bh, b, brand, lang)
        if initials and signer_initials:
            x = w - 24
            for ini in reversed(signer_initials):
                bw = 34
                x -= bw
                c.setStrokeColor(brand)
                c.setStrokeAlpha(0.5)
                c.setFillColor(FILL)
                c.roundRect(x, 12, bw - 4, 18, 3, stroke=1, fill=1)
                c.setFillColor(brand)
                c.setFont("Helvetica-Bold", 8)
                c.drawCentredString(x + (bw - 4) / 2, 18, ini)
        c.save()
        page.merge_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0])

    pages = io.BytesIO()
    c = canvas.Canvas(pages, pagesize=A4)
    W, H = A4
    if loose:
        _page_header(c, brand, t("Signatures", lang), title, document_id, lang)
        bw, bh, gap = (W - 72 - 16) / 2, 96, 16
        for i, b in enumerate(loose):
            col, row = i % 2, i // 2
            y = H - 150 - row * (bh + gap) - bh
            if y < 120:
                c.showPage()
                _page_header(c, brand, t("Signatures (continued)", lang), title, document_id, lang)
                y = H - 150 - bh
            _draw_block(c, 36 + col * (bw + 16), y, bw, bh, b, brand, lang)
        c.drawImage(_qr_image(verify_url), W - 36 - 64, 40, 64, 64)
        c.setFont("Helvetica", 6)
        c.setFillColor(MUTED)
        c.drawCentredString(W - 36 - 32, 32, t("Scan to verify", lang))
        c.showPage()
    _completion_page(c, brand, title, document_id, verify_url, audit, lang, footer_note)
    c.save()
    for p in PdfReader(io.BytesIO(pages.getvalue())).pages:
        writer.add_page(p)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _draw_stamp(c: canvas.Canvas, st: dict, pw: float, ph: float) -> None:
    """Draw one filled field. Field boxes are fractions of the page from the top-left corner."""
    x, bw, bh = st["x"] * pw, st["w"] * pw, st["h"] * ph
    y = ph - st["y"] * ph - bh
    c.setFillColor(INK)
    if st["type"] == "seal":
        _draw_seal(c, st["image"], x, y, bw, bh, pw, ph)
        return
    if st.get("image"):
        c.drawImage(ImageReader(io.BytesIO(st["image"])), x, y, bw, bh, preserveAspectRatio=True, anchor="sw",
                    mask="auto")
        return
    text = str(st.get("text") or "")
    if st["type"] == "checkbox":
        size = min(bw, bh)
        c.setStrokeColor(INK)
        c.setLineWidth(1)
        c.rect(x, y, size, size, stroke=1, fill=0)
        c.setLineWidth(1.6)
        c.line(x + size * .2, y + size * .5, x + size * .42, y + size * .22)
        c.line(x + size * .42, y + size * .22, x + size * .82, y + size * .8)
        return
    font = "Times-Italic" if st.get("script") else "Helvetica"
    size = min(bh * (0.8 if st.get("script") else 0.62), 28 if st.get("script") else 12)
    while size > 5 and c.stringWidth(text, font, size) > bw - 2:
        size -= 0.5
    c.setFont(font, size)
    c.drawString(x + 1, y + (bh - size) / 2 + size * 0.2, text)


def _draw_seal(c: canvas.Canvas, img: bytes, x: float, y: float, bw: float, bh: float, pw: float, ph: float) -> None:
    """The official stamp, overlapping the right part of a signature box like a real rubber stamp."""
    from .stamps import size_for

    iw, ih = size_for(img)
    sh = max(min(bh * 1.8, 100.0), 46.0)        # a stamp is bigger than the signature line
    sw = sh * iw / ih
    if sw > 180:
        sw, sh = 180.0, 180.0 * ih / iw
    sx = x + bw * 0.58                           # overlaps the end of the signature, leaving the name readable
    sy = y + bh / 2 - sh / 2
    sx = min(max(sx, 4), pw - sw - 4)
    sy = min(max(sy, 4), ph - sh - 4)
    c.saveState()
    c.setFillAlpha(0.88)
    c.drawImage(ImageReader(io.BytesIO(img)), sx, sy, sw, sh, mask="auto")
    c.restoreState()


def _page_header(c, brand, heading, title, document_id, lang="en"):
    W, H = A4
    c.setFillColor(brand)
    c.rect(0, H - 8, W, 8, stroke=0, fill=1)
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(36, H - 60, heading)
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 9)
    c.drawString(36, H - 78, f"{title[:80]}  ·  {t('Document ID', lang)} {document_id}")
    c.setStrokeColor(LINE)
    c.line(36, H - 92, W - 36, H - 92)


def _completion_page(c, brand, title, document_id, verify_url, audit, lang="en", footer_note=None):
    """Certificate of completion – who did what, when, from where."""
    W, H = A4
    cont = t("Certificate of completion (continued)", lang)
    _page_header(c, brand, t("Certificate of completion", lang), title, document_id, lang)
    y = H - 118
    c.setFont("Helvetica", 8.5)
    for label, value in audit["summary"]:
        c.setFillColor(MUTED)
        c.drawString(36, y, label)
        c.setFillColor(INK)
        c.drawString(150, y, str(value)[:95])
        y -= 14
    y -= 8
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(36, y, t("Recipients", lang))
    y -= 16
    for r in audit["recipients"]:
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColor(INK)
        c.drawString(36, y, f"{r['order']}. {r['name']}  <{r['email']}>  –  {r['role']}, {r['status']}")
        y -= 12
        c.setFont("Helvetica", 7.5)
        c.setFillColor(MUTED)
        for line in r["lines"]:
            c.drawString(48, y, line[:120])
            y -= 10
        y -= 4
        if y < 160:
            c.showPage()
            _page_header(c, brand, cont, title, document_id, lang)
            y = H - 118
    y -= 6
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(36, y, t("Event history", lang))
    y -= 14
    for when, text in audit["events"]:
        if y < 70:
            c.showPage()
            _page_header(c, brand, cont, title, document_id, lang)
            y = H - 118
        c.setFont("Helvetica", 7.5)
        c.setFillColor(MUTED)
        c.drawString(36, y, fmt_dt(when, lang))
        c.setFillColor(INK)
        c.drawString(150, y, text[:100])
        y -= 11
    c.drawImage(_qr_image(verify_url), W - 36 - 64, 40, 64, 64)
    c.setFont("Helvetica", 6.5)
    c.setFillColor(MUTED)
    c.drawString(36, 44, t("This page is part of the sealed document. The document is certified with the platform's", lang))
    c.drawString(36, 35, t("signing certificate: any change after completion invalidates the signature.", lang))
    if footer_note:
        c.drawString(36, 26, footer_note[:130])
    c.showPage()


def standalone_report(**kwargs) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    brand = _brand(kwargs.pop("brand_color", None))
    _completion_page(c, brand, kwargs["title"], kwargs["document_id"], kwargs["verify_url"], kwargs["audit"],
                     kwargs.get("lang", "en"), kwargs.get("footer_note"))
    c.save()
    return buf.getvalue()

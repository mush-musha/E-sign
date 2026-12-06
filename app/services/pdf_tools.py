"""PDF validation, template filling and visual overlays
(initials, visible signature block, QR code) – FR-SIG-04/05/07/09, NFR-SEC-09."""
from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from datetime import datetime

import qrcode
from pypdf import PdfReader, PdfWriter
from pypdf import Transformation
from pypdf.generic import ArrayObject, NameObject
from reportlab.lib.colors import Color, HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from ..errors import api_error

INK = HexColor("#0f172a")
MUTED = HexColor("#475569")
ACCENT = HexColor("#1d4ed8")
BORDER = Color(0.11, 0.30, 0.85, alpha=0.55)
FILL = Color(0.11, 0.30, 0.85, alpha=0.05)

_DANGEROUS_KEYS = ("/JavaScript", "/JS", "/Launch", "/EmbeddedFiles", "/EmbeddedFile", "/RichMedia")


@dataclass
class PdfInfo:
    page_count: int
    sizes: list[tuple[float, float]]


# --------------------------------------------------------------------------- content credentials
def _is_content_credentials(spec) -> bool:
    """A C2PA "Content Credentials" record: provenance data that AI tools and editors attach to files."""
    try:
        spec = spec.get_object()
        if str(spec.get("/AFRelationship", "")) == "/C2PA_Manifest":
            return True
        ef = spec.get("/EF")
        stream = ef.get_object().get("/F") if ef is not None else None
        subtype = str(stream.get_object().get("/Subtype", "")) if stream is not None else ""
        return subtype.lower() in ("/application/c2pa", "/application#2fc2pa")
    except Exception:  # noqa: BLE001
        return False


def _blank_attachment(spec) -> None:
    """Empty the attached data, so nothing of it is written even if pypdf keeps the object."""
    try:
        ef = spec.get_object().get("/EF")
        for k in ("/F", "/UF"):
            stream = ef.get_object().get(k) if ef is not None else None
            if stream is not None:
                stream = stream.get_object()
                stream.set_data(b"")
                for extra in ("/DL", "/Params"):
                    stream.pop(extra, None)
    except Exception:  # noqa: BLE001
        pass


def strip_content_credentials(data: bytes) -> bytes:
    """Remove C2PA content-credential attachments, which the safety check would otherwise refuse.
    Returns the original bytes when there are none (or the file can't be parsed – validation reports that)."""
    if b"c2pa" not in data.lower() and b"C2PA" not in data:
        return data
    try:
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data), strict=False))
    except Exception:  # noqa: BLE001
        return data
    root = writer._root_object
    changed = False
    af = root.get("/AF")
    if af is not None:
        kept = [x for x in af.get_object() if not _is_content_credentials(x)]
        for x in af.get_object():
            if _is_content_credentials(x):
                _blank_attachment(x)
        if len(kept) != len(af.get_object()):
            changed = True
            if kept:
                root[NameObject("/AF")] = ArrayObject(kept)
            else:
                del root["/AF"]
    names = root.get("/Names")
    if names is not None:
        names = names.get_object()
        ef = names.get("/EmbeddedFiles")
        if ef is not None:
            ef = ef.get_object()
            arr = ef.get("/Names")
            if arr is not None:
                arr = list(arr.get_object())
                kept = []
                for i in range(0, len(arr) - 1, 2):
                    if _is_content_credentials(arr[i + 1]):
                        _blank_attachment(arr[i + 1])
                        changed = True
                    else:
                        kept += [arr[i], arr[i + 1]]
                if kept:
                    ef[NameObject("/Names")] = ArrayObject(kept)
                else:
                    del names["/EmbeddedFiles"]
                    if not [k for k in names.keys()]:
                        del root["/Names"]
    if not changed:
        return data
    try:
        writer.compress_identical_objects(remove_identicals=False, remove_orphans=True)  # drop the detached data
    except Exception:  # noqa: BLE001
        pass
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --------------------------------------------------------------------------- validation
def validate_pdf(data: bytes, max_mb: int) -> PdfInfo:
    if len(data) > max_mb * 1024 * 1024:
        raise api_error("FILE_TOO_LARGE", f"The file exceeds {max_mb} MB.", "document")
    if not data.lstrip()[:5].startswith(b"%PDF-"):
        raise api_error("INVALID_PDF", "The file is not a PDF.", "document")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise api_error("INVALID_PDF", "Encrypted or password-protected PDFs are not accepted.", "document")
        sizes = [(float(p.mediabox.width), float(p.mediabox.height)) for p in reader.pages]
    except Exception as exc:  # noqa: BLE001 - any parser failure means an invalid file
        if hasattr(exc, "code"):
            raise
        raise api_error("INVALID_PDF", "The PDF is corrupt or unreadable.", "document") from exc
    if not sizes:
        raise api_error("INVALID_PDF", "The PDF has no pages.", "document")
    if _has_active_content(reader):
        cleaned = strip_content_credentials(data)
        if cleaned is data or _has_active_content(PdfReader(io.BytesIO(cleaned), strict=False)):
            raise api_error("UNSAFE_PDF", field="document")
    return PdfInfo(page_count=len(sizes), sizes=sizes)


def _has_active_content(reader: PdfReader) -> bool:
    root = reader.trailer["/Root"]
    seen: set[int] = set()

    def walk(obj, depth=0) -> bool:
        if depth > 12:
            return False
        try:
            obj = obj.get_object()
        except Exception:  # noqa: BLE001
            return False
        if id(obj) in seen:
            return False
        seen.add(id(obj))
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in _DANGEROUS_KEYS:
                    return True
                if key == "/S" and value in ("/JavaScript", "/Launch"):
                    return True
                if key in ("/Parent", "/P", "/Contents", "/Resources"):
                    continue
                if walk(value, depth + 1):
                    return True
        elif isinstance(obj, list):
            return any(walk(v, depth + 1) for v in obj)
        return False

    if walk(root):
        return True
    for page in reader.pages:
        if "/AA" in page or any(
            walk(a, 1) for a in (page.get("/Annots") or []) if a is not None
        ):
            return True
    return False


# --------------------------------------------------------------------------- templates
def template_fields(data: bytes) -> list[str]:
    reader = PdfReader(io.BytesIO(data))
    fields = reader.get_fields() or {}
    return sorted(name for name, f in fields.items() if f.get("/FT") in ("/Tx", "/Ch", "/Btn"))


def fill_template(data: bytes, values: dict) -> bytes:
    """Fill AcroForm fields and flatten so the content cannot be edited."""
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    known = set((reader.get_fields() or {}).keys())
    clean = {k: "" if v is None else str(v) for k, v in values.items() if k in known}
    for page in writer.pages:
        if "/Annots" in page:
            writer.update_page_form_field_values(page, clean, auto_regenerate=False, flatten=True)
    # Drop the interactive form: the generated document is final.
    for page in writer.pages:
        annots = page.get("/Annots")
        if annots:
            keep = [a for a in annots if a.get_object().get("/Subtype") != "/Widget"]
            if keep:
                page[NameObject("/Annots")] = ArrayObject(keep)
            else:
                del page["/Annots"]
    if "/AcroForm" in writer._root_object:
        del writer._root_object["/AcroForm"]
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --------------------------------------------------------------------------- overlays
def _page_index(spec, count: int) -> int:
    """1-based page number; negative counts from the end (-1 = last)."""
    try:
        n = int(spec)
    except (TypeError, ValueError):
        n = -1
    idx = n - 1 if n > 0 else count + n
    if not 0 <= idx < count:
        raise api_error("VALIDATION_ERROR", f"Page {spec} does not exist (document has {count} pages).", "page")
    return idx


def _image_from_b64(value: str | None, field: str):
    if not value:
        return None
    try:
        raw = base64.b64decode(value.split(",", 1)[-1], validate=False)
        return ImageReader(io.BytesIO(raw))
    except Exception as exc:  # noqa: BLE001
        raise api_error("VALIDATION_ERROR", "Image is not valid Base64 PNG/JPEG.", field) from exc


def initials_of(name: str) -> str:
    parts = [p for p in name.replace("-", " ").split() if p]
    return "".join(p[0].upper() for p in parts[:3]) or "X"


def _qr_image(data: str) -> ImageReader:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=1, box_size=8)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


def apply_overlays(
    data: bytes,
    *,
    signer_name: str,
    signed_at: datetime,
    document_id: str,
    verify_url: str,
    appearance: dict,
    initials: dict,
    qr: dict,
    lang: str = "en",
) -> bytes:
    """Draw initials, the visible signature block and the QR code onto the pages.

    Coordinates in the API are PDF points measured from the TOP-LEFT corner of the page.
    """
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    count = len(writer.pages)
    draws: dict[int, list] = {}

    # ---- initials (paraph) on chosen pages
    if initials.get("enabled", True):
        pages_spec = initials.get("pages", "all")
        if pages_spec == "all":
            targets = list(range(count))
        elif pages_spec == "last":
            targets = [count - 1]
        elif pages_spec == "all_but_last":
            targets = list(range(max(count - 1, 0))) or [count - 1]
        elif isinstance(pages_spec, list):
            targets = sorted({_page_index(p, count) for p in pages_spec})
        else:
            raise api_error("VALIDATION_ERROR", "initials.pages must be all, last, all_but_last or a list.", "initials.pages")
        text = initials.get("text") or initials_of(signer_name)
        img = _image_from_b64(initials.get("imageBase64"), "initials.imageBase64")
        size = float(initials.get("size", 9))
        for idx in targets:
            draws.setdefault(idx, []).append(("initials", text, img, size, initials))

    # ---- visible signature block
    if appearance.get("visible", True):
        idx = _page_index(appearance.get("page", -1), count)
        draws.setdefault(idx, []).append(("signature", appearance))

    # ---- QR code
    if qr.get("enabled", True):
        idx = _page_index(qr.get("page", -1), count)
        draws.setdefault(idx, []).append(("qr", qr))

    for idx, items in draws.items():
        page = writer.pages[idx]
        llx, lly = float(page.mediabox.left), float(page.mediabox.bottom)
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(w, h))

        def top(y, height):  # convert top-left y to reportlab bottom-left y
            return h - float(y) - float(height)

        for item in items:
            kind = item[0]
            if kind == "initials":
                _, text, img, size, opts = item
                box_w, box_h = float(opts.get("width", 58)), float(opts.get("height", 24))
                x = float(opts.get("x", w - box_w - 24))
                y = float(opts.get("y", h - box_h - 14))
                by = top(y, box_h)
                c.setStrokeColor(BORDER)
                c.setFillColor(FILL)
                c.setLineWidth(0.6)
                c.roundRect(x, by, box_w, box_h, 4, stroke=1, fill=1)
                if img is not None:
                    c.drawImage(img, x + 3, by + 3, box_w - 6, box_h - 6, preserveAspectRatio=True, mask="auto")
                else:
                    c.setFillColor(ACCENT)
                    c.setFont("Helvetica-Bold", size + 2)
                    c.drawCentredString(x + box_w / 2, by + box_h / 2 - 1, text)
                    c.setFillColor(MUTED)
                    c.setFont("Helvetica", 4.5)
                    c.drawCentredString(x + box_w / 2, by + 3.2, f"{idx + 1}/{count}")
            elif kind == "signature":
                opts = item[1]
                bw, bh = float(opts.get("width", 210)), float(opts.get("height", 72))
                x = float(opts.get("x", 36))
                y = float(opts.get("y", h - bh - 48))
                by = top(y, bh)
                c.setStrokeColor(BORDER)
                c.setFillColor(FILL)
                c.setLineWidth(0.8)
                c.roundRect(x, by, bw, bh, 6, stroke=1, fill=1)
                img = _image_from_b64(opts.get("imageBase64"), "signatureAppearance.imageBase64")
                tx = x + 8
                if img is not None:
                    iw = min(bh - 10, bw * 0.38)
                    c.drawImage(img, x + 5, by + 5, iw, bh - 10, preserveAspectRatio=True, mask="auto")
                    tx = x + iw + 12
                lines: list[tuple[str, str, float, Color]] = []
                if opts.get("text"):
                    for i, line in enumerate(str(opts["text"]).splitlines()[:5]):
                        lines.append((line, "Helvetica-Bold" if i == 0 else "Helvetica", 8 if i else 9, INK if i == 0 else MUTED))
                else:
                    from .pdf_text import t as tr

                    lines.append((tr("Digitally signed by", lang), "Helvetica", 6.5, MUTED))
                    if opts.get("showName", True):
                        lines.append((signer_name, "Helvetica-Bold", 9.5, INK))
                    if opts.get("showDate", True):
                        lines.append((tr("Date: {when}", lang, when=f"{signed_at:%Y-%m-%d %H:%M:%S} UTC"), "Helvetica", 7, MUTED))
                    if opts.get("reason"):
                        lines.append((tr("Reason: {reason}", lang, reason=opts["reason"]), "Helvetica", 7, MUTED))
                    if opts.get("location"):
                        lines.append((tr("Location: {location}", lang, location=opts["location"]), "Helvetica", 7, MUTED))
                    lines.append((tr("Ref: {ref}", lang, ref=document_id[:8]), "Helvetica", 6, MUTED))
                cy = by + bh - 13
                max_w = x + bw - tx - 6
                for text, font, size, color in lines:
                    c.setFont(font, size)
                    c.setFillColor(color)
                    while c.stringWidth(text, font, size) > max_w and len(text) > 4:
                        text = text[:-2] + "…" if not text.endswith("…") else text[:-3] + "…"
                    c.drawString(tx, cy, text)
                    cy -= size + 3.5
            elif kind == "qr":
                opts = item[1]
                size = float(opts.get("size", 64))
                x = float(opts.get("x", w - size - 24))
                y = float(opts.get("y", h - size - 48))
                c.drawImage(_qr_image(verify_url), x, top(y, size), size, size)
                c.setFont("Helvetica", 5)
                c.setFillColor(MUTED)
                from .pdf_text import t as tr

                c.drawCentredString(x + size / 2, top(y, size) - 6, tr("Scan to verify", lang))
        c.save()
        overlay = PdfReader(io.BytesIO(buf.getvalue())).pages[0]
        if llx or lly:
            overlay.add_transformation(Transformation().translate(llx, lly))
        page.merge_page(overlay)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def embed_metadata(data: bytes, metadata: dict[str, str]) -> bytes:
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    existing = dict(reader.metadata or {})
    existing.update(metadata)
    writer.add_metadata(existing)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def read_metadata(data: bytes) -> dict:
    try:
        return dict(PdfReader(io.BytesIO(data)).metadata or {})
    except Exception:  # noqa: BLE001
        return {}


# --------------------------------------------------------------------------- PDFs that are already signed
def _is_sig_field(obj) -> bool:
    node = obj
    for _ in range(10):
        if node is None:
            return False
        if node.get("/FT") == "/Sig":
            return True
        parent = node.get("/Parent")
        node = parent.get_object() if parent is not None else None
    return False


def count_signatures(data: bytes) -> int:
    """How many digital signatures (signed signature fields) the PDF already carries."""
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        fields = reader.get_fields() or {}
    except Exception:  # noqa: BLE001
        return 0
    return sum(1 for f in fields.values() if f.get("/FT") == "/Sig" and f.get("/V") is not None)


def flatten_signatures(data: bytes) -> tuple[bytes, int]:
    """Turn existing digital signatures into plain page content.

    A PDF that was already signed (or certified) elsewhere cannot get the platform's
    certification on top, and stamping our pages onto it would break its signature anyway.
    The visible signature appearances are drawn into the pages and the signature fields,
    DocMDP permissions and /Perms are removed, so the document can be sealed. The original
    file is kept unchanged (its SHA-256 is printed on the certificate of completion).
    Returns (new bytes, number of signatures that were flattened)."""
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

    n = count_signatures(data)
    reader = PdfReader(io.BytesIO(data), strict=False)
    has_sig_fields = any(f.get("/FT") == "/Sig" for f in (reader.get_fields() or {}).values())
    if not n and not has_sig_fields and "/Perms" not in reader.trailer["/Root"]:
        return data, 0
    writer = PdfWriter(clone_from=reader)
    counter = 0
    for page in writer.pages:
        annots = page.get("/Annots")
        if annots is None:
            continue
        keep, extra = ArrayObject(), []
        for ref in annots.get_object():
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget" or not _is_sig_field(a):
                keep.append(ref)
                continue
            ap = (a.get("/AP") or {}).get("/N") if a.get("/AP") is not None else None
            rect = [float(v) for v in a.get("/Rect", [0, 0, 0, 0])]
            if ap is None or abs(rect[2] - rect[0]) < 1 or abs(rect[3] - rect[1]) < 1:
                continue
            xobj = ap.get_object()
            if not hasattr(xobj, "get") or "/BBox" not in xobj:
                continue
            # PDF 32000 12.5.5: transform the BBox by the form's /Matrix, then map that box onto /Rect.
            b = [float(v) for v in xobj["/BBox"]]
            m = [float(v) for v in xobj.get("/Matrix", [1, 0, 0, 1, 0, 0])]
            pts = [(x * m[0] + y * m[2] + m[4], x * m[1] + y * m[3] + m[5])
                   for x in (b[0], b[2]) for y in (b[1], b[3])]
            x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
            y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
            bw, bh = (x1 - x0) or 1, (y1 - y0) or 1
            sx, sy = abs(rect[2] - rect[0]) / bw, abs(rect[3] - rect[1]) / bh
            tx, ty = min(rect[0], rect[2]) - x0 * sx, min(rect[1], rect[3]) - y0 * sy
            counter += 1
            name = f"/CaticsFlatSig{counter}"
            res = page.get("/Resources")
            res = res.get_object() if res is not None else DictionaryObject()
            page[NameObject("/Resources")] = res
            xo = res.get("/XObject")
            xo = xo.get_object() if xo is not None else DictionaryObject()
            res[NameObject("/XObject")] = xo
            xo[NameObject(name)] = ap if hasattr(ap, "idnum") else writer._add_object(xobj)
            extra.append(f"q {sx:.6f} 0 0 {sy:.6f} {tx:.4f} {ty:.4f} cm {name} Do Q")
        if len(keep):
            page[NameObject("/Annots")] = keep
        else:
            del page["/Annots"]
        if extra:
            before, after = DecodedStreamObject(), DecodedStreamObject()
            before.set_data(b"q\n")
            after.set_data(("\nQ\n" + "\n".join(extra) + "\n").encode())
            old = page.get("/Contents")
            parts = ArrayObject([writer._add_object(before)])
            if old is not None:
                old_obj = old.get_object()
                if isinstance(old_obj, ArrayObject):
                    parts.extend(old_obj)
                else:
                    parts.append(old if hasattr(old, "idnum") else writer._add_object(old_obj))
            parts.append(writer._add_object(after))
            page[NameObject("/Contents")] = parts
    root = writer._root_object
    if "/Perms" in root:
        del root["/Perms"]
    acro = root.get("/AcroForm")
    if acro is not None:
        acro = acro.get_object()

        def prune(arr):
            out = ArrayObject()
            for ref in arr:
                f = ref.get_object()
                if _is_sig_field(f):
                    continue
                if "/Kids" in f:
                    f[NameObject("/Kids")] = prune(f["/Kids"])
                out.append(ref)
            return out

        acro[NameObject("/Fields")] = prune(acro.get("/Fields", ArrayObject()))
        if "/SigFlags" in acro:
            del acro["/SigFlags"]
        if not len(acro["/Fields"]):
            del root["/AcroForm"]
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), max(n, counter)

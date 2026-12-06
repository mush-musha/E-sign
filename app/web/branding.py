"""Organisation branding (logo, colour, e-mail sender and footer), signer experience,
API keys and registration (KYB) documents."""
from __future__ import annotations

import io
import re

from flask import Response, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user
from PIL import Image

from .. import audit, storage
from ..extensions import db
from ..models import ApiKey, Client, OrgDocument, utcnow
from ..security import hash_secret, new_secret, sha256_hex
from . import ADMINS, SUPER, bp, check_owner, is_super, roles_required

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOC_TYPES = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}
MAX_DOC = 10 * 1024 * 1024


def _org_from_request() -> Client:
    if is_super():
        oid = request.values.get("org", "")
        org = db.session.get(Client, int(oid)) if oid.isdigit() else None
        return org or abort(404)
    return current_user.client


def process_logo(data: bytes) -> bytes:
    """Validate an uploaded logo and normalise it to a PNG of at most 600×200."""
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("The logo must be smaller than 2 MB.")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Upload a PNG or JPEG image.") from exc
    if img.format not in ("PNG", "JPEG", "WEBP"):
        raise ValueError("Upload a PNG or JPEG image.")
    img = img.convert("RGBA")
    img.thumbnail((600, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def process_icon(data: bytes) -> bytes:
    """Square icon (favicon, sidebar mark): centred on a transparent square, 256×256 PNG."""
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("The icon must be smaller than 2 MB.")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Upload a PNG or JPEG image.") from exc
    if img.format not in ("PNG", "JPEG", "WEBP"):
        raise ValueError("Upload a PNG or JPEG image.")
    img = img.convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    side = max(img.size)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
    square = square.resize((256, 256), Image.LANCZOS)
    buf = io.BytesIO()
    square.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


@bp.get("/brand/platform/<kind>.png")
def platform_image(kind):
    from ..models import Setting

    if kind not in ("logo", "icon"):
        abort(404)
    key = Setting.get(f"platform_{kind}_key")
    if not key:
        abort(404)
    return _image_response(key)


@bp.get("/favicon.ico")
@bp.get("/favicon.png")
def favicon():
    key = _favicon_key()
    if key:
        return _image_response(key)
    return redirect(url_for("static", filename="img/favicon.svg"))


@bp.route("/platform/branding", methods=["GET", "POST"])
@roles_required(SUPER)
def platform_branding():
    from ..models import Setting

    if request.method == "POST":
        f = request.form
        try:
            for kind, fn in (("logo", process_logo), ("icon", process_icon)):
                up = request.files.get(kind)
                if up and up.filename:
                    Setting.put(f"platform_{kind}_key", storage.save(fn(up.read()), "branding"))
                elif f.get(f"remove_{kind}") == "on":
                    Setting.put(f"platform_{kind}_key", "")
        except ValueError as err:
            db.session.rollback()
            flash(str(err), "error")
            return redirect(url_for("web.platform_branding"))
        Setting.put("platform_name", (f.get("name") or "").strip()[:60] or "CATICS-SIGN")
        Setting.put("platform_tagline", (f.get("tagline") or "").strip()[:80] or "E-signature platform")
        Setting.put("platform_brand_v", str(int((Setting.get("platform_brand_v") or "0")) + 1))
        _favicon_key()  # browser-tab icon follows the new logo (unless a separate icon is uploaded)
        audit.record("platform.branding", details={"name": f.get("name")})
        db.session.commit()
        flash("Platform branding saved.", "success")
        return redirect(url_for("web.platform_branding"))
    return render_template("web/platform_branding.html")


@bp.get("/brand/<int:cid>/logo.png")
def brand_logo(cid):
    c = db.session.get(Client, cid)
    if c is None or not c.logo_key:
        abort(404)
    return _image_response(c.logo_key)


def favicon_from_logo(png: bytes) -> bytes:
    """A square browser-tab icon made from the platform logo.

    Empty or white margins are trimmed. A wide logo (symbol + name) keeps its left square,
    which is usually the symbol; a squarer logo is used whole. 256×256 PNG."""
    img = Image.open(io.BytesIO(png)).convert("RGBA")

    def trim(im):
        box = im.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        if box and box != (0, 0, im.width, im.height):
            return im.crop(box)
        # opaque image: trim a white / near-white background
        bg = Image.new("RGB", im.size, (255, 255, 255))
        from PIL import ImageChops

        diff = ImageChops.difference(im.convert("RGB"), bg).convert("L").point(lambda v: 255 if v > 24 else 0)
        box = diff.getbbox()
        return im.crop(box) if box else im

    img = trim(img)
    if img.width > img.height * 1.8:
        img = trim(img.crop((0, 0, img.height, img.height)))
    side = int(max(img.size) * 1.08)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    square = square.resize((256, 256), Image.LANCZOS)
    buf = io.BytesIO()
    square.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _favicon_key() -> str | None:
    """Uploaded icon, else an icon made from the logo (created on first use for older installs)."""
    from ..models import Setting

    if Setting.get("platform_icon_key"):
        return Setting.get("platform_icon_key")
    logo = Setting.get("platform_logo_key")
    if not logo:
        return None
    key = Setting.get("platform_favicon_key")
    if key and Setting.get("platform_favicon_from") == logo:
        return key
    try:
        key = storage.save(favicon_from_logo(storage.load(logo)), "branding")
    except Exception:  # noqa: BLE001
        return None
    Setting.put("platform_favicon_key", key)
    Setting.put("platform_favicon_from", logo)
    db.session.commit()
    return key


def _image_response(key: str):
    """Logos change: browsers revalidate (ETag) so a replaced logo shows up at once."""
    resp = Response(storage.load(key), mimetype="image/png")
    resp.set_etag(key)
    resp.cache_control.no_cache = True
    resp.cache_control.public = True
    return resp.make_conditional(request)


# --------------------------------------------------------------------------- branding & signer experience
@bp.route("/settings/branding", methods=["GET", "POST"])
@roles_required(*ADMINS)
def branding():
    if is_super() and not request.values.get("org", "").isdigit():
        return redirect(url_for("web.organisations"))
    org = _org_from_request()
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        if action == "brand":
            if HEX.match(f.get("brand_color", "")):
                org.brand_color = f["brand_color"]
            up = request.files.get("logo")
            if up and up.filename:
                try:
                    org.logo_key = storage.save(process_logo(up.read()), "branding")
                except ValueError as err:
                    flash(str(err), "error")
                    return redirect(request.url)
            elif f.get("remove_logo") == "on":
                org.logo_key = None
            flash("Branding saved.", "success")
        elif action == "signer":
            modes = [m for m in Client.SIGNATURE_MODES if f.get(f"mode_{m}") == "on"]
            if not modes:
                flash("Allow at least one way to sign.", "error")
                return redirect(request.url)
            org.signing_options = {"modes": modes, "allow_decline": f.get("allow_decline") == "on",
                                   "allow_delegate": f.get("allow_delegate") == "on",
                                   "lock_name": f.get("lock_name") == "on"}
            flash("Signer experience saved.", "success")
        audit.record(f"organisation.{action}", object_type="client", object_id=org.id, client_id=org.id)
        db.session.commit()
        return redirect(url_for("web.branding", org=org.id) if is_super() else url_for("web.branding"))
    return render_template("web/branding.html", org=org, opts=org.signer_options)


# --------------------------------------------------------------------------- API keys
@bp.post("/settings/api-keys")
@roles_required(*ADMINS)
def api_key_create():
    org = _org_from_request()
    name = (request.form.get("name") or "").strip()[:120] or "API key"
    prefix = new_secret(6).replace("-", "x").replace("_", "y")[:8].lower()
    secret = new_secret(24)
    days = request.form.get("expires_days", "")
    key = ApiKey(client_id=org.id, name=name, prefix=prefix, secret_hash=hash_secret(secret),
                 created_by_id=current_user.id)
    if days.isdigit() and int(days) > 0:
        from datetime import timedelta

        key.expires_at = utcnow() + timedelta(days=int(days))
    db.session.add(key)
    audit.record("api_key.created", object_type="api_key", object_id=prefix, client_id=org.id, details={"name": name})
    db.session.commit()
    full = f"csk_{prefix}_{secret}"
    flash("API key created. Copy it now – it won't be shown again.", "success")
    from .settings import api_settings

    return api_settings(new_key=full)


@bp.post("/settings/api-keys/<int:kid>/revoke")
@roles_required(*ADMINS)
def api_key_revoke(kid):
    key = db.session.get(ApiKey, kid) or abort(404)
    check_owner(key.client_id)
    key.revoked_at = utcnow()
    audit.record("api_key.revoked", object_type="api_key", object_id=key.prefix, client_id=key.client_id)
    db.session.commit()
    flash(f"API key “{key.name}” revoked.", "success")
    return redirect(url_for("web.api_settings", org=key.client_id) if is_super() else url_for("web.api_settings"))


# --------------------------------------------------------------------------- registration documents
def save_org_document(org: Client, kind: str, upload) -> OrgDocument:
    data = upload.read(MAX_DOC + 1)
    if len(data) > MAX_DOC:
        raise ValueError(f"{upload.filename}: files must be 10 MB or smaller.")
    ctype = (upload.mimetype or "").lower()
    if ctype not in DOC_TYPES:
        raise ValueError(f"{upload.filename}: upload a PDF, PNG or JPEG file.")
    if ctype == "application/pdf" and not data.startswith(b"%PDF"):
        raise ValueError(f"{upload.filename} is not a valid PDF.")
    if ctype != "application/pdf":
        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"{upload.filename} is not a valid image.") from exc
    doc = OrgDocument(client_id=org.id, kind=kind if kind in OrgDocument.KINDS else "other",
                      filename=re.sub(r"[^\w.\- ]+", "_", upload.filename)[:200], content_type=ctype,
                      storage_key=storage.save(data, "kyb"), sha256=sha256_hex(data), size_bytes=len(data))
    db.session.add(doc)
    return doc


@bp.post("/settings/documents")
@roles_required(*ADMINS)
def org_document_upload():
    org = _org_from_request()
    up = request.files.get("file")
    if not up or not up.filename:
        flash("Choose a file.", "error")
    else:
        try:
            d = save_org_document(org, request.form.get("kind", "other"), up)
            audit.record("organisation.document_uploaded", object_type="client", object_id=org.id, client_id=org.id,
                         details={"kind": d.kind, "file": d.filename})
            db.session.commit()
            flash("Document uploaded for review.", "success")
        except ValueError as err:
            flash(str(err), "error")
    return redirect(request.referrer or url_for("web.org_settings"))


@bp.get("/org-documents/<int:did>")
@roles_required(*ADMINS)
def org_document_file(did):
    d = db.session.get(OrgDocument, did) or abort(404)
    check_owner(d.client_id)
    audit.record("organisation.document_viewed", object_type="client", object_id=d.client_id, client_id=d.client_id,
                 details={"file": d.filename}, commit=True)
    return send_file(io.BytesIO(storage.load(d.storage_key)), mimetype=d.content_type,
                     as_attachment=request.args.get("download") == "1", download_name=d.filename)


@bp.post("/org-documents/<int:did>/<decision>")
@roles_required(SUPER)
def org_document_review(did, decision):
    d = db.session.get(OrgDocument, did) or abort(404)
    if decision not in ("accepted", "rejected"):
        abort(400)
    d.status, d.review_note = decision, (request.form.get("note") or "").strip()[:500] or None
    audit.record(f"organisation.document_{decision}", object_type="client", object_id=d.client_id,
                 client_id=d.client_id, details={"file": d.filename, "note": d.review_note})
    db.session.commit()
    flash(f"{d.filename} {decision}.", "success")
    return redirect(url_for("web.organisation_detail", oid=d.client_id))


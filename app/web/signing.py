"""Public signing ceremony for agreement recipients (/s/<token>)."""
from __future__ import annotations

import base64
import io

from flask import Response, abort, flash, redirect, render_template, request, send_file, session, url_for

from .. import storage
from ..errors import ApiError
from ..extensions import db
from ..models import Client, DocumentStatus, utcnow
from ..services import stamps, agreement_pdf, agreements
from . import bp


def _ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip() or None


def _recipient(token):
    r = agreements.by_token(token)
    if r is not None:
        _signer_language(r)
    if r is None:
        abort(404)
    return r


def _signer_language(r) -> None:
    """Signers see the page in the language they chose, else the one set for them, else the organisation's."""
    from flask import g, session

    from .. import i18n

    if request.args.get("lang") in i18n.LANGUAGES or session.get("lang") in i18n.LANGUAGES:
        return
    lang = r.language or r.document.client.language
    if lang in i18n.LANGUAGES:
        g.lang = lang


def _authorized(r) -> bool:
    return r.auth_method == "none" or session.get(f"sig-auth:{r.token}") is True


@bp.get("/brand/<int:cid>.css")
def brand_css(cid):
    """Organisation colour as a stylesheet (keeps the strict CSP: no inline styles)."""
    c = db.session.get(Client, cid)
    color = c.brand_color if c and c.brand_color and c.brand_color.startswith("#") and len(c.brand_color) in (4, 7) else "#1d4ed8"
    css = f":root{{--brand:{color};--accent:{color};}}"
    return Response(css, mimetype="text/css", headers={"Cache-Control": "public, max-age=300"})


@bp.get("/s/<token>")
def ceremony(token):
    r = _recipient(token)
    doc = r.document
    if doc.status in DocumentStatus.SUCCESSFUL and r.status in ("signed", "approved", "copied", "delegated"):
        return render_template("public/sign_done.html", r=r, d=doc, completed=True)
    if not agreements.can_act(r):
        return render_template("public/sign_done.html", r=r, d=doc, completed=False)
    if not _authorized(r):
        return render_template("public/sign_auth.html", r=r, d=doc)
    agreements.mark_viewed(r, _ip(), request.user_agent.string)
    pages = list(range(1, (doc.page_count or 1) + 1))
    others = [x for x in doc.recipients if x.id != r.id and x.role != "cc"]
    from ..services import fields as fieldsvc
    from ..services.pdf_tools import initials_of

    mine = fieldsvc.for_recipient(r)
    if mine:
        return render_template("public/sign_guided.html", r=r, d=doc, pages=pages, others=others, fields=mine,
                               stamp_user=stamps.user_for(r),
                               initials=initials_of(r.name), today=utcnow().strftime("%d %b %Y"),
                               opts=doc.client.signer_options)
    return render_template("public/sign.html", r=r, d=doc, pages=pages, others=others, stamp_user=stamps.user_for(r))


@bp.post("/s/<token>/auth")
def ceremony_auth(token):
    r = _recipient(token)
    from ..services import auth_guard

    if request.form.get("action") == "send":
        wait = agreements.issue_email_otp(r)
        if wait:
            flash(f"Please wait {auth_guard.wait_text(wait)} before asking for another code.", "error")
        elif r.auth_method == "sms_otp":
            flash(f"We sent a 6-digit code by SMS to your mobile ending in {(r.phone or '')[-3:]}.", "info")
        else:
            flash(f"We sent a 6-digit code to {r.email}.", "info")
    elif auth_guard.locked_for(r.auth_guard):
        flash(f"Too many wrong codes. Try again in {auth_guard.wait_text(auth_guard.locked_for(r.auth_guard))}.", "error")
    elif agreements.check_auth(r, request.form.get("code", "")):
        session[f"sig-auth:{r.token}"] = True
    elif auth_guard.locked_for(r.auth_guard):
        flash("Too many wrong codes. Signing is blocked for 30 minutes and the sender has been told.", "error")
    else:
        flash("That code is not correct or has expired.", "error")
    return redirect(url_for("web.ceremony", token=token))


@bp.get("/s/<token>/page/<int:n>.png")
def ceremony_page(token, n):
    r = _recipient(token)
    if not _authorized(r) or r.document.status not in (DocumentStatus.OUT_FOR_SIGNATURE,) + tuple(DocumentStatus.SUCCESSFUL):
        abort(403)
    pdf = storage.load(r.document.original_key)
    if not 1 <= n <= agreement_pdf.page_count(pdf):
        abort(404)
    png = agreement_pdf.render_page_png(pdf, n - 1, 1000)
    return Response(png, mimetype="image/png", headers={"Cache-Control": "private, max-age=600"})


@bp.post("/s/<token>/sign")
def ceremony_sign(token):
    r = _recipient(token)
    if not _authorized(r):
        abort(403)
    kind = request.form.get("kind", "typed")
    value = request.form.get("typed_name", "")
    if kind == "drawn":
        value = request.form.get("drawn", "")
    elif kind == "uploaded":
        f = request.files.get("upload")
        value = "data:image/png;base64," + base64.b64encode(f.read(600_001)).decode() if f and f.filename else ""
    values = {k[2:]: v for k, v in request.form.items() if k.startswith("f_")}
    try:
        agreements.sign(r, kind=kind, value=value, ip=_ip(), ua=request.user_agent.string,
                        consent=request.form.get("consent") == "on", values=values,
                        initials=request.form.get("initials"))
    except ApiError as err:
        flash(err.message, "error")
        return redirect(url_for("web.ceremony", token=token))
    return redirect(url_for("web.ceremony", token=token))


@bp.post("/s/<token>/decline")
def ceremony_decline(token):
    r = _recipient(token)
    if not _authorized(r):
        abort(403)
    try:
        agreements.decline(r, request.form.get("reason", ""), _ip())
    except ApiError as err:
        flash(err.message, "error")
    return redirect(url_for("web.ceremony", token=token))


@bp.post("/s/<token>/delegate")
def ceremony_delegate(token):
    r = _recipient(token)
    if not _authorized(r):
        abort(403)
    try:
        new = agreements.delegate(r, request.form.get("name", ""), request.form.get("email", ""), _ip())
        flash(f"Sent to {new.name} ({new.email}).", "success")
    except ApiError as err:
        flash(err.message, "error")
    return redirect(url_for("web.ceremony", token=token))


@bp.get("/s/<token>/download")
def ceremony_download(token):
    r = _recipient(token)
    doc = r.document
    if not doc.signed_key or r.status not in ("signed", "approved", "copied"):
        abort(404)
    from .. import audit

    audit.record("document.downloaded", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 actor_type="public", actor_label=r.email, commit=True)
    return send_file(io.BytesIO(storage.load(doc.signed_key)), mimetype="application/pdf", as_attachment=True,
                     download_name=f"{(doc.title or doc.external_reference)[:60]}.pdf")

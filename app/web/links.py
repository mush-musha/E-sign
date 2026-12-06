"""Sign links: public, reusable signing forms (link or QR code). Each response becomes an
agreement for the person who filled in the form, optionally countersigned by the organisation."""
from __future__ import annotations

import re
import secrets
from datetime import timedelta

from flask import Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func

from .. import audit, storage
from ..errors import ApiError
from ..extensions import db
from ..models import Client, Document, DocumentStatus, SignLink, utcnow
from ..services import agreements, gdrive, pdf_tools, qr, signing
from . import SENDERS, bp, check_owner, is_super, roles_required, scope, selected_org_id
from .views import _templates_for

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def link_url(link: SignLink) -> str:
    return agreements.public_url(f"/l/{link.token}")


def _link_or_404(lid: int) -> SignLink:
    link = db.session.get(SignLink, lid) or abort(404)
    check_owner(link.client_id)
    return link


def _int(v, lo=1, hi=100000):
    v = (v or "").strip()
    return max(lo, min(int(v), hi)) if v.isdigit() else None


@bp.route("/links", methods=["GET", "POST"])
@roles_required(*SENDERS)
def links():
    orgs = db.session.query(Client).filter_by(status="active").order_by(Client.is_main.desc(), Client.name).all() if is_super() else []
    if request.method == "POST":
        f = request.form
        try:
            org = db.session.get(Client, int(f.get("org") or 0)) if is_super() else current_user.client
            if org is None:
                raise ApiError("VALIDATION_ERROR", "Choose the organisation.", 422, "org")
            name = f.get("name", "").strip()
            if len(name) < 2:
                raise ApiError("VALIDATION_ERROR", "Give the link a name.", 422, "name")
            link = SignLink(client_id=org.id, token=secrets.token_urlsafe(12), name=name[:200],
                            title=(f.get("title") or name).strip()[:255], message=f.get("message") or None,
                            auth_method="email_otp" if f.get("verify") == "on" else "none",
                            max_responses=_int(f.get("max_responses")),
                            save_to_drive=f.get("save_to_drive") == "on", deposit=f.get("deposit") == "on",
                            created_by_id=current_user.id)
            days = _int(f.get("expires_days"), 1, 3650)
            if days:
                link.expires_at = utcnow() + timedelta(days=days)
            if f.get("source") == "template":
                tpl = signing.find_template(org, f.get("template"))
                link.template_id, link.page_count = tpl.id, tpl.page_count
            else:
                up = request.files.get("pdf")
                if not up or not up.filename:
                    raise ApiError("VALIDATION_ERROR", "Choose a PDF or a template.", 422, "pdf")
                data = pdf_tools.strip_content_credentials(up.read())
                from flask import current_app

                info = pdf_tools.validate_pdf(data, current_app.config["MAX_UPLOAD_MB"])
                link.pdf_key, link.page_count = storage.save(data, "links"), info.page_count
            cs_email = f.get("countersigner_email", "").strip().lower()
            if cs_email:
                if not EMAIL.match(cs_email):
                    raise ApiError("VALIDATION_ERROR", "The countersigner e-mail is not valid.", 422, "countersigner_email")
                link.countersigner_email = cs_email
                link.countersigner_name = (f.get("countersigner_name") or cs_email).strip()[:200]
            db.session.add(link)
            db.session.flush()
            audit.record("sign_link.created", object_type="sign_link", object_id=link.id, client_id=org.id,
                         details={"name": link.name})
            db.session.commit()
            flash("Sign link created. Share the link or print the QR code.", "success")
            return redirect(url_for("web.link_detail", lid=link.id))
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
    rows = scope(db.session.query(SignLink), SignLink.client_id).order_by(SignLink.created_at.desc()).all()
    completed = dict(db.session.query(Document.sign_link_id, func.count(Document.id)).filter(
        Document.sign_link_id.isnot(None), Document.status.in_(DocumentStatus.SUCCESSFUL)).group_by(
        Document.sign_link_id).all())
    oid = selected_org_id()
    drive = gdrive.connection(oid) is not None
    return render_template("web/links.html", rows=rows, completed=completed, orgs=orgs,
                           templates=_templates_for(None if is_super() else current_user.client_id),
                           drive=drive, form=request.form, link_url=link_url)


@bp.get("/links/<int:lid>")
@roles_required(*SENDERS)
def link_detail(lid):
    link = _link_or_404(lid)
    docs = db.session.query(Document).filter_by(sign_link_id=link.id).order_by(Document.created_at.desc()).limit(50).all()
    counts = dict(db.session.query(Document.status, func.count(Document.id)).filter_by(sign_link_id=link.id)
                  .group_by(Document.status).all())
    signed = sum(v for k, v in counts.items() if k in DocumentStatus.SUCCESSFUL)
    return render_template("web/link_detail.html", link=link, docs=docs, counts=counts, signed=signed,
                           url=link_url(link))


@bp.get("/links/<int:lid>/qr.<fmt>")
@roles_required(*SENDERS)
def link_qr(lid, fmt):
    link = _link_or_404(lid)
    if fmt == "svg":
        return Response(qr.svg(link_url(link)), mimetype="image/svg+xml")
    if fmt == "png":
        return Response(qr.png(link_url(link), box=16), mimetype="image/png", headers={
            "Content-Disposition": f"attachment; filename=sign-link-{link.id}.png"})
    abort(404)


@bp.post("/links/<int:lid>/<action>")
@roles_required(*SENDERS)
def link_action(lid, action):
    link = _link_or_404(lid)
    if action == "pause":
        link.status = "paused"
    elif action == "resume":
        link.status = "active"
    elif action == "end":
        link.status = "ended"
    elif action == "limits":
        link.max_responses = _int(request.form.get("max_responses"))
        days = _int(request.form.get("expires_days"), 1, 3650)
        link.expires_at = utcnow() + timedelta(days=days) if days else None
        if link.status == "ended":
            link.status = "active"
    else:
        abort(400)
    audit.record(f"sign_link.{action}", object_type="sign_link", object_id=link.id, client_id=link.client_id)
    db.session.commit()
    flash({"pause": "Link paused.", "resume": "Link active again.", "end": "Link ended.",
           "limits": "Limits updated."}[action], "success")
    return redirect(url_for("web.link_detail", lid=lid))


# --------------------------------------------------------------------------- public form
def _public_link(token) -> SignLink:
    link = db.session.query(SignLink).filter_by(token=token).one_or_none()
    if link is None:
        abort(404)
    from flask import g, session

    if session.get("lang") not in ("en", "fr") and link.client.language in ("en", "fr"):
        g.lang = link.client.language
    return link


@bp.route("/l/<token>", methods=["GET", "POST"])
def link_public(token):
    link = _public_link(token)
    state = link.state if link.client.is_operational else "paused"
    fields = [f for f in (link.template.fields if link.template else []) if f not in ("name", "email")]
    if state != "active":
        return render_template("public/link.html", link=link, d=link, state=state, fields=[], form={})
    form = request.form
    if request.method == "POST":
        name, email = form.get("name", "").strip(), form.get("email", "").strip().lower()
        error = None
        if len(name) < 2:
            error = "Enter your full name."
        elif not EMAIL.match(email):
            error = "Enter a valid e-mail address."
        elif form.get("website"):  # honeypot field, hidden from people
            error = "Please try again."
        if error:
            flash(error, "error")
            return render_template("public/link.html", link=link, d=link, state=state, fields=fields, form=form)
        try:
            if link.template:
                values = {k: form.get(f"field_{k}", "")[:500] for k in fields}
                values.update({"name": name, "email": email})
                pdf = pdf_tools.fill_template(storage.load(link.template.storage_key), values)
            else:
                pdf = storage.load(link.pdf_key)
            recipients = [{"name": name, "email": email, "role": "signer",
                           "authMethod": link.auth_method, "order": 1}]
            if link.countersigner_email:
                recipients.append({"name": link.countersigner_name or link.countersigner_email,
                                   "email": link.countersigner_email, "role": "signer", "order": 2})
            doc = agreements.create(
                link.client, pdf=pdf, title=f"{link.title} – {name}", recipients=recipients,
                sender=link.created_by, routing="sequential", message=link.message, channel="web",
                external_reference=f"LINK-{link.id}", template=link.template, sign_link_id=link.id,
                deposit_target_id="default" if link.deposit else None,
                save_to_drive=True if link.save_to_drive else None, save_contacts=True)
            link.responses = (link.responses or 0) + 1
            link.last_response_at = utcnow()
            db.session.commit()
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
            return render_template("public/link.html", link=link, d=link, state=state, fields=fields, form=form)
        first = next(r for r in doc.recipients if r.order_index == 1)
        return redirect(url_for("web.ceremony", token=first.token))
    return render_template("public/link.html", link=link, d=link, state=state, fields=fields, form=form)


@bp.get("/l/<token>/preview/<int:n>.png")
def link_preview(token, n):
    link = _public_link(token)
    if link.state != "active" or not 1 <= n <= min(link.page_count or 1, 3):
        abort(404)
    from ..services import agreement_pdf

    pdf = storage.load(link.template.storage_key if link.template else link.pdf_key)
    return Response(agreement_pdf.render_page_png(pdf, n - 1, 800), mimetype="image/png",
                    headers={"Cache-Control": "public, max-age=600"})

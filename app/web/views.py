"""Console pages – every query is scoped to the user's organisation (super admins see all)."""
from __future__ import annotations

import csv
import io
import json

from flask import Response, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import func, or_

from .. import audit, storage
from ..errors import ApiError
from ..extensions import db
from ..models import (
    CHANNELS,
    Alert,
    AuditLog,
    Certificate,
    Client,
    DepositTarget,
    Document,
    DocumentStatus,
    Role,
    Signatory,
    Template,
    User,
    utcnow,
)
from ..security import new_secret, sha256_hex
from ..services import agreements, deposit, pdf_tools, pki, signing, verification
from . import ADMINS, AUDIT, READERS, SENDERS, bp, check_owner, is_super, roles_required, scope, selected_org_id
from ..services import urls


def _int_arg(name):
    v = request.args.get(name, "")
    return int(v) if v.isdigit() else None


def _orgs():
    return db.session.query(Client).order_by(Client.is_main.desc(), Client.name).all() if is_super() else []


# --------------------------------------------------------------------------- auth
@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("web.home"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if _too_many_failures(email):
            audit.record("user.login", result="failure", actor_type="public", actor_label=email[:100],
                         details={"reason": "throttled"}, commit=True)
            flash("Too many failed sign-ins. Wait 15 minutes and try again.", "error")
            return render_template("web/login.html"), 429
        user = db.session.query(User).filter_by(email=email).one_or_none()
        if user and user.active and user.check_password(request.form.get("password", "")):
            if not user.is_superadmin and (user.client is None or not user.client.is_operational):
                status = user.client.status if user.client else "missing"
                flash("Your organisation is awaiting approval by the platform administrator." if status == "pending"
                      else "Your organisation is not active. Contact the platform administrator.", "error")
                return render_template("web/login.html")
            nxt = request.args.get("next", "")
            nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("web.home")
            if user.totp_enabled:
                session["2fa_uid"], session["2fa_next"] = user.id, nxt
                session["2fa_started"] = utcnow().timestamp()
                return redirect(url_for("web.login_verify"))
            return _complete_login(user, nxt)
        audit.record("user.login", result="failure", actor_type="public", actor_label=email[:100], commit=True)
        flash("Wrong e-mail or password.", "error")
    return render_template("web/login.html")


def _too_many_failures(email: str) -> bool:
    """Slow down password guessing: too many failed sign-ins for this e-mail or from this address."""
    from datetime import timedelta

    from ..models import AuditLog

    limit = current_app.config.get("LOGIN_MAX_FAILURES", 8)
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip() or None
    since = utcnow() - timedelta(minutes=15)
    q = db.session.query(AuditLog.id).filter(AuditLog.action == "user.login", AuditLog.result == "failure",
                                             AuditLog.created_at >= since)
    by_email = q.filter(AuditLog.actor_label == email[:100]).count()
    by_ip = q.filter(AuditLog.ip == ip).count() if ip else 0
    return by_email >= limit or by_ip >= limit * 3


def _complete_login(user: User, nxt: str):
    login_user(user)
    user.last_login_at = utcnow()
    audit.record("user.login", object_type="user", object_id=user.id,
                 details={"2fa": bool(user.totp_enabled)})
    db.session.commit()
    return redirect(nxt)


@bp.route("/login/verify", methods=["GET", "POST"])
def login_verify():
    """Second step of sign-in for users with two-factor authentication."""
    from ..services import twofa

    uid = session.get("2fa_uid")
    started = session.get("2fa_started") or 0
    if not uid or utcnow().timestamp() - started > 600:
        session.pop("2fa_uid", None)
        flash("Please sign in again.", "info")
        return redirect(url_for("web.login"))
    user = db.session.get(User, uid)
    if user is None or not user.active:
        return redirect(url_for("web.login"))
    if request.method == "POST":
        tries = session.get("2fa_tries", 0) + 1
        session["2fa_tries"] = tries
        if tries > 5:
            for k in ("2fa_uid", "2fa_next", "2fa_tries", "2fa_started"):
                session.pop(k, None)
            audit.record("user.login_2fa", result="failure", actor_type="public", actor_label=user.email,
                         details={"reason": "too many attempts"}, commit=True)
            flash("Too many wrong codes. Sign in again.", "error")
            return redirect(url_for("web.login"))
        if twofa.check(user, request.form.get("code", "")):
            nxt = session.get("2fa_next") or url_for("web.dashboard")
            for k in ("2fa_uid", "2fa_next", "2fa_tries", "2fa_started"):
                session.pop(k, None)
            return _complete_login(user, nxt)
        db.session.commit()  # a used recovery code is consumed even if the TOTP failed
        audit.record("user.login_2fa", result="failure", actor_type="public", actor_label=user.email, commit=True)
        flash("That code is not correct.", "error")
    return render_template("web/login_verify.html", user=user)


@bp.post("/logout")
@login_required
def logout():
    audit.record("user.logout", object_type="user", object_id=current_user.id, commit=True)
    logout_user()
    return redirect(url_for("web.login"))


# --------------------------------------------------------------------------- documents
def _documents_query():
    q = db.session.query(Document).join(Signatory, Signatory.id == Document.signatory_id)
    q = scope(q, Document.client_id)
    term = request.args.get("q", "").strip()
    if term:
        like = f"%{term}%"
        q = q.filter(or_(Document.external_reference.ilike(like), Document.public_id.ilike(like),
                         Document.title.ilike(like), Signatory.external_id.ilike(like),
                         Signatory.full_name.ilike(like)))
    if request.args.get("status"):
        q = q.filter(Document.status == request.args["status"])
    if request.args.get("channel"):
        q = q.filter(Document.channel == request.args["channel"])
    if request.args.get("workflow"):
        q = q.filter(Document.workflow == request.args["workflow"])
    if request.args.get("bulk"):
        q = q.filter(Document.bulk_id == request.args["bulk"])
    if request.args.get("day"):  # drill-down from the BI chart
        from datetime import date, datetime, time, timedelta, timezone

        try:
            d = date.fromisoformat(request.args["day"])
            span = int(request.args.get("span", 1))
            start = datetime.combine(d, time.min, tzinfo=timezone.utc)
            q = q.filter(Document.created_at >= start, Document.created_at < start + timedelta(days=span))
        except ValueError:
            pass
    if request.args.get("segment"):
        q = q.filter(Signatory.segment == request.args["segment"].upper())
    tab = request.args.get("tab", "")
    if tab in TABS and TABS[tab][1]:
        q = q.filter(Document.status.in_(TABS[tab][1]))
    if tab not in TABS and not request.args.get("status") and not request.args.get("folder"):
        q = q.filter(Document.status != DocumentStatus.DRAFT)
    if tab == "mine":
        from ..models import Recipient

        q = q.filter(Document.id.in_(db.session.query(Recipient.document_id).filter(
            Recipient.email == current_user.email.lower(), Recipient.status.in_(["sent", "viewed"]))))
    if request.args.get("folder", "").isdigit():
        q = q.filter(Document.folder_id == int(request.args["folder"]))
    return q.order_by(Document.created_at.desc())


TABS = {
    "all": ("All documents", [s for s in DocumentStatus.ALL if s != DocumentStatus.DRAFT]),
    "drafts": ("Drafts", [DocumentStatus.DRAFT]),
    "mine": ("Waiting for me", [DocumentStatus.OUT_FOR_SIGNATURE]),
    "progress": ("In progress", [DocumentStatus.OUT_FOR_SIGNATURE, DocumentStatus.AWAITING, DocumentStatus.PROCESSING,
                                 DocumentStatus.RECEIVED]),
    "scheduled": ("Scheduled", [DocumentStatus.SCHEDULED]),
    "completed": ("Completed", DocumentStatus.SUCCESSFUL),
    "declined": ("Declined", [DocumentStatus.DECLINED]),
    "expired": ("Expired", [DocumentStatus.EXPIRED]),
    "recalled": ("Recalled", [DocumentStatus.CANCELLED]),
    "failed": ("Failed", [DocumentStatus.FAILED]),
}


@bp.get("/documents")
@roles_required(*READERS)
def documents():
    from sqlalchemy import func

    from ..models import Folder

    page = max(_int_arg("page") or 1, 1)
    p = _documents_query().paginate(page=page, per_page=25, error_out=False)
    counts = dict(scope(db.session.query(Document.status, func.count(Document.id)), Document.client_id)
                  .group_by(Document.status).all())
    tab_counts = {k: sum(counts.get(st, 0) for st in v[1]) for k, v in TABS.items() if k != "mine"}
    folders = scope(db.session.query(Folder), Folder.client_id).order_by(Folder.name).all()
    fcounts = dict(scope(db.session.query(Document.folder_id, func.count(Document.id)), Document.client_id)
                   .filter(Document.folder_id.isnot(None)).group_by(Document.folder_id).all())
    tab = request.args.get("tab") or ("" if any(request.args.get(k) for k in ("status", "day", "bulk", "folder"))
                                      else "all")
    return render_template("web/documents.html", p=p, statuses=DocumentStatus.ALL, channels=CHANNELS, orgs=_orgs(),
                           tabs=TABS, tab=tab, tab_counts=tab_counts, folders=folders, fcounts=fcounts)


@bp.get("/documents/export.csv")
@roles_required(*READERS)
def documents_export():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["documentId", "externalReference", "title", "organisation", "workflow", "signatoryId", "signatory",
                "segment", "channel", "status", "createdAt", "signedAt", "depositedAt", "signedSha256"])
    for d in _documents_query().limit(50000):
        w.writerow([d.public_id, d.external_reference, d.title or "", d.client.code, d.workflow, d.signatory.external_id,
                    d.signatory.full_name, d.signatory.segment or "", d.channel, d.status, d.created_at.isoformat(),
                    d.signed_at.isoformat() if d.signed_at else "", d.deposited_at.isoformat() if d.deposited_at else "",
                    d.signed_sha256 or ""])
    audit.record("documents.exported", commit=True)
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=catics-sign-documents.csv"})


def _doc_or_404(public_id) -> Document:
    doc = db.session.query(Document).filter_by(public_id=public_id).one_or_none()
    if doc is None:
        abort(404)
    check_owner(doc.client_id)
    return doc


@bp.get("/documents/<public_id>")
@roles_required(*READERS)
def document_detail(public_id):
    doc = _doc_or_404(public_id)
    trail = (db.session.query(AuditLog).filter_by(object_type="document", object_id=doc.public_id)
             .order_by(AuditLog.id).all())
    targets = db.session.query(DepositTarget).filter_by(client_id=doc.client_id, active=True).all()
    active = agreements.active_recipients(doc) if doc.workflow == "agreement" and doc.status != "scheduled" else []
    from ..services import gdrive

    return render_template("web/document_detail.html", d=doc, trail=trail, targets=targets, active=active,
                           drive_connected=gdrive.connection(doc.client_id) is not None,
                           verify_url=f"{urls.base_url()}/v/{doc.verify_token}")


@bp.get("/documents/<public_id>/file/<kind>")
@roles_required(*READERS)
def document_file(public_id, kind):
    doc = _doc_or_404(public_id)
    if kind == "audit-report":
        return send_file(io.BytesIO(agreements.audit_report_pdf(doc, request.args.get('lang') if request.args.get('lang') in ('en', 'fr') else None)), mimetype="application/pdf", as_attachment=True,
                         download_name=f"{doc.external_reference}_audit-report.pdf")
    key = doc.signed_key if kind == "signed" else doc.original_key if kind == "original" else None
    if not key:
        abort(404)
    audit.record("document.downloaded", object_type="document", object_id=doc.public_id, details={"kind": kind},
                 commit=True)
    return send_file(io.BytesIO(storage.load(key)), mimetype="application/pdf", as_attachment=True,
                     download_name=f"{doc.external_reference}_{kind}.pdf")


@bp.post("/documents/<public_id>/redeposit")
@roles_required(*ADMINS)
def document_redeposit(public_id):
    doc = _doc_or_404(public_id)
    if request.form.get("target"):
        t = db.session.get(DepositTarget, int(request.form["target"]))
        if t and t.client_id == doc.client_id:
            doc.deposit_target_id = t.id
    if not doc.signed_key or not doc.deposit_target_id:
        flash("This document is not signed or has no deposit target.", "error")
    else:
        audit.record("document.redeposit_requested", object_type="document", object_id=doc.public_id)
        db.session.commit()
        deposit.schedule(doc.id)
        flash("Deposit started. Refresh in a few seconds to see the result.", "success")
    return redirect(url_for("web.document_detail", public_id=public_id))


@bp.post("/documents/redeposit-failed")
@roles_required(*ADMINS)
def redeposit_failed():
    docs = scope(db.session.query(Document), Document.client_id).filter_by(status=DocumentStatus.DEPOSIT_FAILED).all()
    for d in docs:
        deposit.schedule(d.id)
    audit.record("documents.redeposit_failed", details={"count": len(docs)}, commit=True)
    flash(f"Re-deposit started for {len(docs)} document(s).", "success")
    return redirect(url_for("web.documents", status="deposit_failed"))


# --------------------------------------------------------------------------- quick sign (single signatory, like the API)
@bp.route("/sign", methods=["GET", "POST"])
@roles_required(*SENDERS)
def sign():
    clients = (db.session.query(Client).filter_by(active=True, status="active").order_by(Client.is_main.desc(), Client.name).all()
               if is_super() else [current_user.client])
    templates = _templates_for(None if is_super() else current_user.client_id)
    form = request.form
    if request.method == "POST":
        try:
            cid = int(form.get("client", 0) or 0) if is_super() else current_user.client_id
            client = db.session.get(Client, cid)
            if client is None:
                raise ApiError("VALIDATION_ERROR", "Choose an organisation.", 422, "client")
            initials_pages = form.get("initials_pages", "all")
            payload = {
                "externalReference": form.get("external_reference"),
                "title": form.get("title"),
                "channel": form.get("channel"),
                "signatory": {"signatoryId": form.get("signatory_id"), "fullName": form.get("full_name"),
                              "phone": form.get("phone"), "email": form.get("email"),
                              "segment": form.get("segment"), "idNumber": form.get("id_number")},
                "signatureAppearance": {"reason": form.get("reason") or None, "location": form.get("location") or None,
                                        "visible": form.get("visible") == "on"},
                "initials": {"enabled": initials_pages != "none",
                             **({"pages": initials_pages} if initials_pages != "none" else {})},
                "qrCode": {"enabled": form.get("qr") == "on"},
                "consent": {"mode": "none", "acceptedAt": utcnow().isoformat()},
                "deposit": "default" if form.get("deposit") == "on" else False,
            }
            normalized = signing.normalize_request(payload, client)
            tpl = None
            if form.get("source") == "template":
                tpl = signing.find_template(client, form.get("template"))
                values = {k[6:]: v for k, v in form.items() if k.startswith("field_")}
                pdf = pdf_tools.fill_template(storage.load(tpl.storage_key), values)
            else:
                f = request.files.get("pdf")
                if not f or not f.filename:
                    raise ApiError("VALIDATION_ERROR", "Choose a PDF file.", 422, "pdf")
                pdf = f.read()
            doc, _, _ = signing.create_and_sign(client, normalized, pdf, f"console-{new_secret(9)}", template=tpl,
                                                request_ip=request.remote_addr)
            flash("Document signed.", "success")
            return redirect(url_for("web.document_detail", public_id=doc.public_id))
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
    return render_template("web/sign.html", clients=clients, templates=templates, channels=CHANNELS, form=form)


def _templates_for(client_id: int | None):
    q = db.session.query(Template).filter_by(active=True)
    if client_id:
        q = q.filter((Template.client_id == client_id) | (Template.client_id.is_(None)))
    return q.order_by(Template.name).all()


# --------------------------------------------------------------------------- templates
@bp.route("/templates", methods=["GET", "POST"])
@roles_required(*READERS)
def templates():
    if request.method == "POST":
        if not current_user.is_admin:
            abort(403)
        f = request.files.get("pdf")
        code = (request.form.get("code") or "").strip().upper().replace(" ", "_")
        name = (request.form.get("name") or "").strip()
        if not f or not code or not name:
            flash("Name, code and PDF are required.", "error")
            return redirect(url_for("web.templates"))
        data = pdf_tools.strip_content_credentials(f.read())
        try:
            info = pdf_tools.validate_pdf(data, current_app.config["MAX_UPLOAD_MB"])
            fields = pdf_tools.template_fields(data)
        except ApiError as err:
            flash(err.message, "error")
            return redirect(url_for("web.templates"))
        if is_super():
            client_id = int(request.form["client"]) if request.form.get("client") else None
        else:
            client_id = current_user.client_id
        same = db.session.query(Template).filter_by(code=code, client_id=client_id)
        latest = same.order_by(Template.version.desc()).first()
        defaults = {"initials": {"pages": request.form.get("initials_pages", "all")},
                    "signatureAppearance": {"reason": request.form.get("reason") or "Electronic signature"},
                    "qrCode": {"enabled": request.form.get("qr") == "on"}}
        if request.form.get("initials_pages") == "none":
            defaults["initials"] = {"enabled": False}
        tpl = Template(code=code, name=name, client_id=client_id, description=request.form.get("description"),
                       version=(latest.version + 1) if latest else 1, fields=fields, defaults=defaults,
                       storage_key=storage.save(data, "templates"), sha256=sha256_hex(data), page_count=info.page_count,
                       category=(request.form.get("category") or "").strip()[:40] or None,
                       language=request.form.get("language") if request.form.get("language") in ("en", "fr") else None)
        for old in same.filter_by(active=True):
            old.active = False
        db.session.add(tpl)
        db.session.flush()
        audit.record("template.created", object_type="template", object_id=tpl.id, client_id=client_id,
                     details={"code": code, "version": tpl.version, "fields": fields})
        db.session.commit()
        flash(f"Template {code} v{tpl.version} saved with {len(fields)} field(s).", "success")
        return redirect(url_for("web.templates"))
    q = db.session.query(Template)
    if not is_super():
        q = q.filter((Template.client_id == current_user.client_id) | (Template.client_id.is_(None)))
    base = q
    lang, cat, search = request.args.get("lang", ""), request.args.get("category", ""), request.args.get("q", "").strip()
    if lang in ("en", "fr"):
        q = q.filter(Template.language == lang)
    if cat:
        q = q.filter(Template.category == cat)
    if search:
        like = f"%{search.lower()}%"
        from sqlalchemy import func as _f

        q = q.filter(_f.lower(Template.name).like(like) | _f.lower(Template.description).like(like)
                     | _f.lower(Template.code).like(like))
    if request.args.get("show") != "retired":
        q = q.filter(Template.active.is_(True))
    rows = q.order_by(Template.client_id.is_(None), Template.category, Template.name, Template.version.desc()).all()
    categories = sorted({c for (c,) in base.with_entities(Template.category).distinct() if c})
    return render_template("web/templates.html", rows=rows, clients=_orgs(), categories=categories,
                           lang=lang, category=cat, search=search)


@bp.post("/templates/<int:tid>/copy")
@roles_required(*ADMINS)
def template_copy(tid):
    """Copy a shared (library) template into the organisation so its admins can change it."""
    from ..models import Field

    src = _template_or_404(tid)
    if is_super():
        cid = int(request.form["client"]) if request.form.get("client", "").isdigit() else None
    else:
        cid = current_user.client_id
    data = storage.load(src.storage_key)
    code = f"{src.code}-COPY"
    n = db.session.query(Template).filter(Template.client_id == cid, Template.code.like(f"{code}%")).count()
    tpl = Template(code=code if not n else f"{code}{n + 1}", name=src.name, client_id=cid,
                   description=src.description, version=1, fields=list(src.fields or []),
                   defaults=dict(src.defaults or {}), roles=[dict(r) for r in (src.roles or [])], routing=src.routing,
                   message=src.message, storage_key=storage.save(data, "templates"), sha256=src.sha256,
                   page_count=src.page_count, category=src.category, language=src.language)
    db.session.add(tpl)
    db.session.flush()
    for f in db.session.query(Field).filter_by(template_id=src.id):
        db.session.add(Field(template_id=tpl.id, role_key=f.role_key, type=f.type, page=f.page, x=f.x, y=f.y,
                             w=f.w, h=f.h, required=f.required, label=f.label))
    audit.record("template.copied", object_type="template", object_id=tpl.id, client_id=cid,
                 details={"from": src.code})
    db.session.commit()
    flash(f"“{tpl.name}” copied to your templates. Change its roles and fields as you need.", "success")
    return redirect(url_for("web.template_edit", tid=tpl.id))


def _template_or_404(tid, write=False) -> Template:
    tpl = db.session.get(Template, tid) or abort(404)
    if not is_super():
        if tpl.client_id not in (None, current_user.client_id) or (write and tpl.client_id is None):
            abort(404)
    return tpl


@bp.post("/templates/<int:tid>/toggle")
@roles_required(*ADMINS)
def template_toggle(tid):
    tpl = _template_or_404(tid, write=True)
    tpl.active = not tpl.active
    audit.record("template.updated", object_type="template", object_id=tid, details={"active": tpl.active})
    db.session.commit()
    return redirect(url_for("web.templates"))


@bp.get("/templates/<int:tid>/file")
@roles_required(*READERS)
def template_file(tid):
    tpl = _template_or_404(tid)
    return send_file(io.BytesIO(storage.load(tpl.storage_key)), mimetype="application/pdf",
                     download_name=f"{tpl.code}_v{tpl.version}.pdf")


# --------------------------------------------------------------------------- certificate (platform)
@bp.route("/certificate", methods=["GET", "POST"])
@roles_required(*READERS)
def certificate():
    if request.method == "POST":
        if not is_super():
            abort(403)
        action = request.form.get("action")
        if action in ("upload", "test_cert"):
            try:
                if action == "upload":
                    up = request.files.get("p12")
                    if not up or not up.filename:
                        raise ApiError("VALIDATION_ERROR", "Choose the .p12 or .pfx file.", 422, "p12")
                    c = pki.install_keystore(up.read(), request.form.get("password", ""))
                    audit.record("certificate.uploaded", object_type="certificate", object_id=c.serial_number,
                                 details={"subject": c.subject})
                    msg = f"Certificate installed: {c.subject}."
                else:
                    c = pki.create_test_certificate((current_user.client.name if current_user.client else None)
                                                    or "CATICS")
                    audit.record("certificate.test_created", object_type="certificate", object_id=c.serial_number)
                    msg = "Temporary test certificate created. Replace it with your real certificate before going live."
                db.session.commit()
                sealed, failing = agreements.retry_failed_seals(actor=current_user.email)
                if sealed or failing:
                    msg += f" Documents waiting to be sealed: {sealed} sealed" + (f", {failing} still failing." if failing else ".")
                flash(msg, "success")
            except ApiError as err:
                db.session.rollback()
                flash(err.message, "error")
        elif action == "retry_seals":
            sealed, failing = agreements.retry_failed_seals(actor=current_user.email)
            flash(f"{sealed} document(s) sealed" + (f", {failing} still failing." if failing else "."),
                  "success" if not failing else "error")
        elif action == "sync":
            try:
                pki.reset_signer_cache()
                c = pki.sync_certificate_from_keystore()
                audit.record("certificate.synced", object_type="certificate", object_id=c.serial_number, commit=True)
                flash("Certificate reloaded from the key store.", "success")
            except Exception as exc:  # noqa: BLE001
                flash(f"Could not load certificate: {exc}", "error")
        elif action == "volume":
            c = pki.current_certificate() or abort(404)
            try:
                add = int(request.form.get("add", "0"))
            except ValueError:
                add = 0
            if add <= 0:
                flash("Enter a positive number of signatures.", "error")
            else:
                c.volume_total += add
                audit.record("certificate.volume_added", object_type="certificate", object_id=c.serial_number,
                             details={"added": add, "total": c.volume_total})
                db.session.commit()
                flash(f"Added {add:,} signatures.", "success")
        return redirect(url_for("web.certificate"))
    cert = pki.current_certificate()
    history = db.session.query(Certificate).order_by(Certificate.created_at.desc()).all() if is_super() else []
    org = None if is_super() else current_user.client
    waiting = 0
    if is_super():
        waiting = db.session.query(Document).filter(Document.workflow == "agreement", Document.status == "failed",
                                                    Document.error_code == "SIGNING_FAILED").count()
    return render_template("web/certificate.html", cert=cert, history=history, org=org,
                           installed=pki.is_installed(), test_cert=pki.is_test_certificate(cert), waiting=waiting)


# --------------------------------------------------------------------------- deposit targets
@bp.get("/deposit-targets")
@roles_required(*ADMINS)
def deposit_targets():
    rows = scope(db.session.query(DepositTarget), DepositTarget.client_id).order_by(
        DepositTarget.client_id, DepositTarget.name).all()
    return render_template("web/deposit_targets.html", rows=rows)


@bp.route("/deposit-targets/new", methods=["GET", "POST"])
@bp.route("/deposit-targets/<int:tid>", methods=["GET", "POST"])
@roles_required(*ADMINS)
def deposit_target_form(tid=None):
    t = db.session.get(DepositTarget, tid) if tid else DepositTarget(kind="sftp", remote_path="/upload")
    if tid:
        if t is None:
            abort(404)
        check_owner(t.client_id)
    orgs = _orgs() or [current_user.client]
    if request.method == "POST":
        f = request.form
        t.client_id = int(f["client"]) if is_super() else current_user.client_id
        t.name = f.get("name", "").strip() or "Deposit target"
        t.kind = f.get("kind") if f.get("kind") in DepositTarget.KINDS else "sftp"
        t.host = f.get("host") or None
        t.port = int(f["port"]) if f.get("port", "").isdigit() else None
        t.username = f.get("username") or None
        if f.get("password"):
            t.password = f["password"]
        if f.get("private_key"):
            t.private_key = f["private_key"]
        t.remote_path = f.get("remote_path") or "/"
        t.filename_pattern = f.get("filename_pattern") or "{external_ref}_{document_id}_{date}.pdf"
        t.subfolder_pattern = f.get("subfolder_pattern") or None
        t.active = f.get("active") == "on"
        t.is_default = f.get("is_default") == "on"
        if t.kind == "ftp" and f.get("accept_plain_ftp") != "on":
            flash("Plain FTP sends credentials in clear text. Tick the risk acceptance box or choose FTPS/SFTP.", "error")
            return render_template("web/deposit_target_form.html", t=t, clients=orgs, kinds=DepositTarget.KINDS)
        if t.kind != "directory" and not t.host:
            flash("Host is required for FTP/FTPS/SFTP.", "error")
            return render_template("web/deposit_target_form.html", t=t, clients=orgs, kinds=DepositTarget.KINDS)
        if t.kind == "directory" and not is_super():
            flash("Only the platform administrator can configure server directories.", "error")
            return render_template("web/deposit_target_form.html", t=t, clients=orgs, kinds=DepositTarget.KINDS)
        if not tid:
            db.session.add(t)
        db.session.flush()
        if t.is_default:
            db.session.query(DepositTarget).filter(DepositTarget.client_id == t.client_id,
                                                   DepositTarget.id != t.id).update({"is_default": False})
        audit.record("deposit_target.saved", object_type="deposit_target", object_id=t.id, client_id=t.client_id,
                     details={"kind": t.kind, "host": t.host, "path": t.remote_path})
        db.session.commit()
        flash("Deposit target saved.", "success")
        return redirect(url_for("web.deposit_targets"))
    return render_template("web/deposit_target_form.html", t=t, clients=orgs, kinds=DepositTarget.KINDS)


@bp.post("/deposit-targets/<int:tid>/test")
@roles_required(*ADMINS)
def deposit_target_test(tid):
    t = db.session.get(DepositTarget, tid) or abort(404)
    check_owner(t.client_id)
    ok, msg = deposit.test_connection(t)
    audit.record("deposit_target.tested", object_type="deposit_target", object_id=t.id, client_id=t.client_id,
                 result="success" if ok else "failure", details={"message": msg[:200]}, commit=True)
    flash(("Connection OK – " if ok else "Connection failed – ") + msg, "success" if ok else "error")
    return redirect(url_for("web.deposit_targets"))


# --------------------------------------------------------------------------- users
@bp.route("/users", methods=["GET", "POST"])
@roles_required(*ADMINS)
def users():
    roles = ([Role.SUPERADMIN] if is_super() else []) + Role.ORG_ROLES
    if request.method == "POST":
        f = request.form
        email = f.get("email", "").strip().lower()
        role = f.get("role") if f.get("role") in roles else Role.ANALYST
        org_id = (int(f["org"]) if f.get("org") else None) if is_super() else current_user.client_id
        invite = f.get("mode", "invite") != "password"
        if role != Role.SUPERADMIN and not org_id:
            flash("Choose the organisation this user belongs to.", "error")
        elif not email or "@" not in email:
            flash("Enter the person's e-mail address.", "error")
        elif not invite and len(f.get("password", "")) < 10:
            flash("Enter a password of at least 10 characters, or send an invitation instead.", "error")
        elif db.session.query(User).filter(func.lower(User.email) == email).first():
            flash("A user with that e-mail exists.", "error")
        elif invite:
            from .invites import create_invited

            create_invited(email=email, name=(f.get("name") or "").strip(), role=role, inviter=current_user,
                           client_id=None if role == Role.SUPERADMIN else org_id,
                           job_title=(f.get("job_title") or "").strip()[:120] or None, can_stamp=bool(f.get("can_stamp")))
            flash(f"Invitation sent to {email}. They choose their own password from the link (valid 7 days).",
                  "success")
        else:
            u = User(email=email, name=f.get("name") or email, role=role,
                     client_id=None if role == Role.SUPERADMIN else org_id,
                     job_title=(f.get("job_title") or "").strip()[:120] or None, can_stamp=bool(f.get("can_stamp")))
            u.set_password(f["password"])
            db.session.add(u)
            audit.record("user.created", object_type="user", object_id=email, client_id=u.client_id,
                         details={"role": u.role})
            db.session.commit()
            flash(f"User {email} created.", "success")
        return redirect(url_for("web.users", **({"org": request.args["org"]} if request.args.get("org") else {})))
    q = scope(db.session.query(User), User.client_id)
    return render_template("web/users.html", rows=q.order_by(User.client_id, User.email).all(), roles=roles,
                           role_labels=Role.LABELS, orgs=_orgs())


@bp.post("/users/<int:uid>/toggle")
@roles_required(*ADMINS)
def user_toggle(uid):
    u = db.session.get(User, uid) or abort(404)
    check_owner(u.client_id)
    if u.id == current_user.id:
        flash("You cannot deactivate yourself.", "error")
    else:
        u.active = not u.active
        audit.record("user.updated", object_type="user", object_id=u.email, client_id=u.client_id,
                     details={"active": u.active})
        db.session.commit()
    return redirect(request.referrer or url_for("web.users"))


# --------------------------------------------------------------------------- audit & alerts
@bp.get("/audit")
@roles_required(*AUDIT)
def audit_log():
    q = scope(db.session.query(AuditLog), AuditLog.client_id)
    if request.args.get("action"):
        q = q.filter(AuditLog.action.ilike(f"%{request.args['action']}%"))
    if request.args.get("object"):
        q = q.filter(AuditLog.object_id.ilike(f"%{request.args['object']}%"))
    if request.args.get("result"):
        q = q.filter(AuditLog.result == request.args["result"])
    p = q.order_by(AuditLog.id.desc()).paginate(page=max(_int_arg("page") or 1, 1), per_page=50, error_out=False)
    chain = audit.verify_chain() if request.args.get("verify") and is_super() else None
    return render_template("web/audit.html", p=p, chain=chain, orgs=_orgs())


@bp.get("/alerts")
@roles_required(*READERS)
def alerts():
    q = db.session.query(Alert)
    if not is_super():
        q = q.filter(Alert.client_id == current_user.client_id)
    rows = q.order_by(Alert.acknowledged, Alert.created_at.desc()).limit(200).all()
    return render_template("web/alerts.html", rows=rows)


@bp.post("/alerts/<int:aid>/ack")
@roles_required(*ADMINS)
def alert_ack(aid):
    a = db.session.get(Alert, aid) or abort(404)
    if not is_super() and a.client_id != current_user.client_id:
        abort(404)
    a.acknowledged = True
    audit.record("alert.acknowledged", object_type="alert", object_id=aid, client_id=a.client_id)
    db.session.commit()
    return redirect(request.referrer or url_for("web.alerts"))


# --------------------------------------------------------------------------- public verification
@bp.get("/v/<token>")
def verify_public(token):
    doc = db.session.query(Document).filter_by(verify_token=token).one_or_none()
    audit.record("document.verify_page", actor_type="public", object_type="document",
                 object_id=doc.public_id if doc else None, result="success" if doc else "failure", commit=True)
    return render_template("public/verify_token.html", d=doc,
                           masked=verification.mask_name(doc.signatory.full_name) if doc else None)


@bp.route("/verify", methods=["GET", "POST"])
def verify_upload():
    result = None
    if request.method == "POST":
        f = request.files.get("pdf")
        if not f or not f.filename:
            flash("Choose a signed PDF to check.", "error")
        else:
            data = f.read(current_app.config["MAX_UPLOAD_MB"] * 1024 * 1024 + 1)
            result = verification.validate(data)
            audit.record("document.verified", actor_type="public", details={"sha256": result["sha256"],
                                                                             "valid": result["valid"]}, commit=True)
    # a document issued here: show its organisation's current logo
    doc = None
    if result and result.get("knownDocument"):
        doc = db.session.query(Document).filter_by(public_id=result["knownDocument"].get("documentId")).one_or_none()
    return render_template("public/verify_upload.html", r=result, d=doc)


@bp.app_errorhandler(403)
def forbidden(_):
    if request.path.startswith("/api/"):
        return {"status": "error", "error": {"code": "FORBIDDEN", "message": "Forbidden"}}, 403
    return render_template("web/error.html", code=403, message="You do not have access to this page."), 403


@bp.app_errorhandler(404)
def not_found(_):
    if request.path.startswith("/api/"):
        return {"status": "error", "error": {"code": "NOT_FOUND", "message": "Not found"}}, 404
    return render_template("web/error.html", code=404, message="This page does not exist."), 404


@bp.app_template_global()
def json_pretty(value):
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)

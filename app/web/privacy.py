"""Personal data: the public "Your data" page (export / erasure for anyone who received a document),
the organisation's data-request queue and retention settings, and the account holder's own data."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from flask import Response, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import audit
from ..extensions import db
from ..models import AuditLog, DataRequest, User, _aware, utcnow
from ..services import mailer, privacy
from . import ADMINS, bp, is_super, roles_required

EMAIL_MAX_CODES_PER_HOUR = 5
SESSION_MINUTES = 30


def _code_hash(email: str, code: str) -> str:
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"privacy:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _email_ref(email: str) -> str:
    return hashlib.sha256(f"privacy:{email}".encode()).hexdigest()[:32]


def _verified_email() -> str | None:
    v = session.get("privacy_ok") or {}
    if not v or v.get("until", 0) < utcnow().timestamp():
        return None
    return v.get("email")


def _zip_response(data: bytes, name: str) -> Response:
    return Response(data, mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


# --------------------------------------------------------------------------- public "Your data"
@bp.route("/privacy", methods=["GET", "POST"])
def privacy_portal():
    if _verified_email():
        return redirect(url_for("web.privacy_me"))
    pending = session.get("privacy_pending")
    if request.method == "POST":
        action = request.form.get("action", "send")
        if action == "send":
            email = privacy._norm(request.form.get("email", ""))
            if "@" not in email or len(email) > 255:
                flash("Enter the e-mail address the documents were sent to.", "error")
                return redirect(url_for("web.privacy_portal"))
            ref = _email_ref(email)
            recent = db.session.query(AuditLog).filter(AuditLog.action == "privacy.code_sent",
                                                       AuditLog.object_id == ref,
                                                       AuditLog.created_at > utcnow() - timedelta(hours=1)).count()
            if recent >= EMAIL_MAX_CODES_PER_HOUR:
                flash("Too many codes were requested for this address. Try again in an hour.", "error")
                return redirect(url_for("web.privacy_portal"))
            code = f"{secrets.randbelow(10**6):06d}"
            session["privacy_pending"] = {"email": email, "hash": _code_hash(email, code), "attempts": 0,
                                          "until": (utcnow() + timedelta(minutes=15)).timestamp()}
            # Same answer whether or not we hold data for this address (no account discovery).
            mailer.send(to_email=email, to_name=None, subject="Your code to see your personal data",
                        template="otp", kind="privacy_code", code=code, title="Your personal data", minutes=15,
                        lang=getattr(g, "lang", None))
            audit.record("privacy.code_sent", actor_type="public", object_type="privacy", object_id=ref)
            db.session.commit()
            flash("If this address received documents through the platform, a 6-digit code is on its way.", "info")
            return redirect(url_for("web.privacy_portal"))
        if action == "verify" and pending:
            if pending.get("until", 0) < utcnow().timestamp() or pending.get("attempts", 0) >= 5:
                session.pop("privacy_pending", None)
                flash("The code expired. Ask for a new one.", "error")
                return redirect(url_for("web.privacy_portal"))
            code = (request.form.get("code") or "").strip()
            if not hmac.compare_digest(pending["hash"], _code_hash(pending["email"], code)):
                pending["attempts"] = pending.get("attempts", 0) + 1
                session["privacy_pending"] = pending
                flash("That code is not correct.", "error")
                return redirect(url_for("web.privacy_portal"))
            session.pop("privacy_pending", None)
            session["privacy_ok"] = {"email": pending["email"],
                                     "until": (utcnow() + timedelta(minutes=SESSION_MINUTES)).timestamp()}
            audit.record("privacy.verified", actor_type="public", object_type="privacy",
                         object_id=_email_ref(pending["email"]), commit=True)
            return redirect(url_for("web.privacy_me"))
        if action == "restart":
            session.pop("privacy_pending", None)
            return redirect(url_for("web.privacy_portal"))
    return render_template("public/privacy.html", pending=pending)


@bp.get("/privacy/me")
def privacy_me():
    email = _verified_email()
    if not email:
        return redirect(url_for("web.privacy_portal"))
    orgs = privacy.organisations_for(email)
    rows = [{"org": o, "summary": privacy.summary(email, o.id),
             "request": db.session.query(DataRequest).filter(
                 DataRequest.email == email, DataRequest.client_id == o.id,
                 DataRequest.kind == "erasure").order_by(DataRequest.id.desc()).first()} for o in orgs]
    return render_template("public/privacy_me.html", email=email, rows=rows,
                           grace=current_app.config.get("ERASURE_GRACE_DAYS", 30))


@bp.get("/privacy/me/export.zip")
def privacy_export():
    email = _verified_email() or abort(403)
    audit.record("privacy.exported", actor_type="public", object_type="privacy", object_id=_email_ref(email),
                 commit=True)
    return _zip_response(privacy.export_zip(email), "my-data.zip")


@bp.post("/privacy/me/erase")
def privacy_erase():
    email = _verified_email() or abort(403)
    allowed = {o.id for o in privacy.organisations_for(email)}
    ids = [int(v) for v in request.form.getlist("org") if v.isdigit() and int(v) in allowed]
    if not ids:
        flash("Choose at least one organisation.", "error")
        return redirect(url_for("web.privacy_me"))
    if request.form.get("confirm") != "on":
        flash("Tick the box to confirm.", "error")
        return redirect(url_for("web.privacy_me"))
    reqs = privacy.create_requests(email, client_ids=ids, reason=request.form.get("reason"),
                                   lang=getattr(g, "lang", None))
    for r in reqs:
        privacy.notify_person(r, "received")
    flash("Your request was sent to each organisation. You will receive an e-mail when it is done.", "success")
    return redirect(url_for("web.privacy_me"))


@bp.post("/privacy/signout")
def privacy_signout():
    session.pop("privacy_ok", None)
    return redirect(url_for("web.privacy_portal"))


# --------------------------------------------------------------------------- organisation queue
def _org_scope(q):
    if is_super():
        org = request.args.get("org", "")
        return q.filter(DataRequest.client_id == int(org)) if org.isdigit() else q
    return q.filter(DataRequest.client_id == current_user.client_id)


def _get_request(pid: str) -> DataRequest:
    req = db.session.query(DataRequest).filter_by(public_id=pid).one_or_none() or abort(404)
    if not is_super() and req.client_id != current_user.client_id:
        abort(404)
    return req


@bp.route("/settings/data-requests", methods=["GET", "POST"])
@roles_required(*ADMINS)
def data_requests():
    org = current_user.client if not is_super() else None
    if request.method == "POST" and org is not None:
        f = request.form
        days = f.get("retention", "")
        if days == "custom":
            days = f.get("retention_custom", "")
        org.retention_days = int(days) if str(days).isdigit() and int(days) > 0 else None
        contact = (f.get("privacy_contact") or "").strip()[:255]
        org.privacy_contact = contact or None
        audit.record("settings.privacy", object_type="client", object_id=org.id,
                     details={"retentionDays": org.retention_days})
        db.session.commit()
        flash("Data protection settings saved.", "success")
        return redirect(url_for("web.data_requests"))
    status = request.args.get("status", "open")
    q = _org_scope(db.session.query(DataRequest))
    counts = {s: _org_scope(db.session.query(DataRequest)).filter(DataRequest.status == s).count()
              for s in ("open", "on_hold", "completed", "rejected")}
    if status in DataRequest.STATUSES:
        q = q.filter(DataRequest.status == status)
    rows = q.order_by(DataRequest.created_at.desc()).limit(300).all()
    return render_template("web/data_requests.html", rows=rows, status=status, counts=counts, org=org,
                           grace=current_app.config.get("ERASURE_GRACE_DAYS", 30))


@bp.get("/settings/data-requests/<pid>")
@roles_required(*ADMINS)
def data_request_detail(pid):
    req = _get_request(pid)
    summ = privacy.summary(req.email, req.client_id) if req.status in ("open", "on_hold") else None
    return render_template("web/data_request.html", req=req, summary=summ)


@bp.post("/settings/data-requests/<pid>/<action>")
@roles_required(*ADMINS)
def data_request_action(pid, action):
    req = _get_request(pid)
    note = (request.form.get("note") or "").strip()[:2000]
    if action == "erase" and req.status in ("open", "on_hold"):
        req.delete_documents = request.form.get("delete_documents") == "on"
        counts = privacy.erase(req, by=current_user)
        flash(f"Erased: {counts['recipients']} recipient entr(ies), {counts['contacts']} contact(s), "
              f"{counts['emails']} e-mail(s)" + (f", {counts['documentsDeleted']} document(s) deleted"
                                                 if counts["documentsDeleted"] else "") + ".", "success")
    elif action in ("hold", "reject") and req.status in ("open", "on_hold"):
        if not note:
            flash("Give a reason – the person will see it.", "error")
            return redirect(url_for("web.data_request_detail", pid=pid))
        req.status, req.admin_note, req.handled_by_id = ("on_hold" if action == "hold" else "rejected"), note, \
            current_user.id
        if action == "reject":
            req.completed_at = utcnow()
        privacy.close_alert(req)
        audit.record(f"privacy.{action}", object_type="data_request", object_id=req.public_id,
                     client_id=req.client_id, details={"note": note[:200]})
        db.session.commit()
        privacy.notify_person(req, "on_hold" if action == "hold" else "rejected")
        flash("The request was put on hold." if action == "hold" else "The request was declined.", "success")
    elif action == "reopen" and req.status == "on_hold":
        req.status = "open"
        req.due_at = max(_aware(req.due_at) if req.due_at else utcnow(), utcnow() + timedelta(days=1))
        audit.record("privacy.reopened", object_type="data_request", object_id=req.public_id, client_id=req.client_id)
        db.session.commit()
        flash("The request is open again.", "success")
    else:
        abort(400)
    return redirect(url_for("web.data_request_detail", pid=pid))


@bp.get("/settings/data-requests/<pid>/export.zip")
@roles_required(*ADMINS)
def data_request_export(pid):
    req = _get_request(pid)
    if req.status == "completed":
        abort(404)
    audit.record("privacy.exported", object_type="data_request", object_id=req.public_id, client_id=req.client_id,
                 commit=True)
    return _zip_response(privacy.export_zip(req.email, req.client_id), "personal-data.zip")


@bp.post("/settings/data-export")
@roles_required(*ADMINS)
def data_export_for():
    """Export what the organisation holds about an e-mail address (requests made by letter, phone…)."""
    email = privacy._norm(request.form.get("email", ""))
    if "@" not in email:
        flash("Enter an e-mail address.", "error")
        return redirect(url_for("web.data_requests"))
    cid = current_user.client_id if not is_super() else (int(request.form["org"]) if request.form.get("org", "").isdigit() else None)
    audit.record("privacy.exported", object_type="privacy", object_id=_email_ref(email), client_id=cid,
                 details={"by": "admin"}, commit=True)
    return _zip_response(privacy.export_zip(email, cid), "personal-data.zip")


@bp.post("/settings/data-requests/new")
@roles_required(*ADMINS)
def data_request_new():
    """Record an erasure request received outside the platform."""
    email = privacy._norm(request.form.get("email", ""))
    cid = current_user.client_id if not is_super() else (int(request.form["org"]) if request.form.get("org", "").isdigit() else None)
    if "@" not in email or cid is None:
        flash("Enter the person's e-mail address" + (" and choose the organisation." if is_super() else "."), "error")
        return redirect(url_for("web.data_requests"))
    reqs = privacy.create_requests(email, client_ids=[cid], reason=request.form.get("reason"),
                                   name=(request.form.get("name") or "").strip()[:200] or None)
    return redirect(url_for("web.data_request_detail", pid=reqs[0].public_id))


# --------------------------------------------------------------------------- my account
@bp.get("/account/data.zip")
@login_required
def account_export():
    audit.record("privacy.exported", object_type="user", object_id=current_user.id, commit=True)
    return _zip_response(privacy.export_zip(current_user.email, None, include_pdfs=False, user=current_user),
                         "my-account-data.zip")


@bp.post("/account/delete")
@login_required
def account_delete_request():
    user = current_user
    if not user.check_password(request.form.get("password", "")):
        flash("Your password is not correct.", "error")
        return redirect(url_for("web.account"))
    if user.is_superadmin and db.session.query(User).filter_by(role="superadmin", active=True).count() <= 1:
        flash("You are the only super admin. Give another person the super admin role first.", "error")
        return redirect(url_for("web.account"))
    reqs = privacy.create_requests(user.email, client_ids=[user.client_id] if user.client_id else [None],
                                   reason=request.form.get("reason"), name=user.name, lang=user.language, user=user)
    privacy.notify_person(reqs[0], "received")
    flash("Your request was sent to your organisation's administrators. Your account stays usable until it is "
          "carried out.", "success")
    return redirect(url_for("web.account"))


@bp.app_context_processor
def _privacy_counts():
    def open_data_requests() -> int:
        if not current_user or not current_user.is_authenticated or current_user.role not in ADMINS:
            return 0
        q = db.session.query(func.count(DataRequest.id)).filter(DataRequest.status == "open")
        if not current_user.is_superadmin:
            q = q.filter(DataRequest.client_id == current_user.client_id)
        return q.scalar() or 0

    def all_orgs():
        from ..models import Client

        return db.session.query(Client).order_by(Client.is_main.desc(), Client.name).all() if is_super() else []

    return {"open_data_requests": open_data_requests, "all_orgs": all_orgs}


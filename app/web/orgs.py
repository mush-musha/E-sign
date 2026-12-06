"""Organisations: self-registration, super-admin registration and monitoring, approval,
quotas, organisation settings (branding, API credentials) and platform settings."""
from __future__ import annotations

import re
from datetime import timedelta

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_user
from sqlalchemy import func

from .. import audit
from ..extensions import db
from ..models import (
    Alert,
    Client,
    DepositTarget,
    Document,
    DocumentStatus,
    OrgStatus,
    Role,
    Setting,
    User,
    utcnow,
)
from ..security import hash_secret, new_secret
from ..services import mailer
from . import ADMINS, SUPER, bp, roles_required
from ..services import urls

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def registration_mode() -> str:
    return Setting.get("registration_mode", current_app.config["REGISTRATION_MODE"])


def require_documents() -> bool:
    return Setting.get("registration_documents", "0") == "1"


def _unique_code(name: str) -> str:
    base = re.sub(r"[^A-Z0-9]", "", name.upper())[:10] or "ORG"
    code, i = base, 1
    while db.session.query(Client.id).filter_by(code=code).first():
        i += 1
        code = f"{base[:8]}{i}"
    return code


def create_organisation(*, name: str, admin_name: str, admin_email: str, password: str, status: str,
                        self_registered: bool, country=None, sector=None, phone=None, quota=None) -> tuple[Client, User]:
    org = Client(name=name.strip()[:200], code=_unique_code(name), client_key=f"cs_{new_secret(12)}",
                 secret_hash=hash_secret(new_secret()), webhook_secret=new_secret(24), status=status,
                 active=status != OrgStatus.SUSPENDED, contact_name=admin_name, contact_email=admin_email,
                 phone=phone, country=country, sector=sector, self_registered=self_registered,
                 approved_at=utcnow() if status == OrgStatus.ACTIVE else None, signature_quota=quota)
    db.session.add(org)
    db.session.flush()
    user = User(email=admin_email, name=admin_name, role=Role.ORG_ADMIN, client_id=org.id)
    user.set_password(password)
    db.session.add(user)
    db.session.flush()
    audit.record("organisation.registered", object_type="client", object_id=org.id, client_id=org.id,
                 details={"name": org.name, "self": self_registered, "status": status, "admin": admin_email})
    return org, user


def _default_quota() -> int | None:
    v = Setting.get("default_org_quota", "")
    return int(v) if v and v.isdigit() else None


# --------------------------------------------------------------------------- self-registration
@bp.route("/register", methods=["GET", "POST"])
def register():
    mode = registration_mode()
    if mode == "closed":
        return render_template("public/register.html", closed=True, form={})
    form = request.form
    if request.method == "POST":
        name, admin_name = form.get("org_name", "").strip(), form.get("admin_name", "").strip()
        email, password = form.get("email", "").strip().lower(), form.get("password", "")
        error = None
        if len(name) < 2 or len(admin_name) < 2:
            error = "Organisation and administrator names are required."
        elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            error = "Enter a valid e-mail."
        elif len(password) < 10:
            error = "Choose a password of at least 10 characters."
        elif password != form.get("password2"):
            error = "The passwords do not match."
        elif form.get("terms") != "on":
            error = "Please accept the terms of service."
        elif db.session.query(User.id).filter_by(email=email).first():
            error = "An account with this e-mail already exists."
        elif db.session.query(Client.id).filter(func.lower(Client.name) == name.lower()).first():
            error = "An organisation with this name is already registered."
        uploads = [(k, request.files.get(f"doc_{k}")) for k in ("registration", "id", "tax")]
        uploads = [(k, u) for k, u in uploads if u and u.filename]
        if not error and require_documents() and not any(k == "registration" for k, _ in uploads):
            error = "Please attach your business registration certificate."
        if error:
            flash(error, "error")
            return render_template("public/register.html", form=form, closed=False, mode=mode,
                                   require_docs=require_documents())
        status = OrgStatus.ACTIVE if mode == "open" else OrgStatus.PENDING
        org, user = create_organisation(name=name, admin_name=admin_name, admin_email=email, password=password,
                                        status=status, self_registered=True, country=form.get("country"),
                                        sector=form.get("sector"), phone=form.get("phone"), quota=_default_quota())
        from .branding import save_org_document

        try:
            for kind, up in uploads:
                save_org_document(org, kind, up)
        except ValueError as err:
            db.session.rollback()
            flash(str(err), "error")
            return render_template("public/register.html", form=form, closed=False, mode=mode,
                                   require_docs=require_documents())
        db.session.add(Alert(kind="org_registration", severity="warning" if status == OrgStatus.PENDING else "info",
                             message=f"New organisation registered: {org.name} ({email})"
                                     + (" – awaiting approval." if status == OrgStatus.PENDING else "."),
                             dedupe_key=f"org_registration:{org.id}"))
        for su in db.session.query(User).filter_by(role=Role.SUPERADMIN, active=True):
            mailer.send(to_email=su.email, to_name=su.name, subject=f"New organisation: {org.name}", kind="org_registered",
                        template="notice", heading="A new organisation registered",
                        paragraphs=[f"{org.name} ({org.country or 'country not given'}) registered with {email}.",
                                    "Review and approve it in the Organisations console." if status == OrgStatus.PENDING
                                    else "It is active already (open registration)."],
                        url=f"{urls.base_url()}/organisations/{org.id}", button="Review")
        db.session.commit()
        if status == OrgStatus.ACTIVE:
            login_user(user)
            flash(f"Welcome to CATICS-SIGN, {org.name}!", "success")
            return redirect(url_for("web.org_settings"))
        return render_template("public/register_done.html", org=org)
    return render_template("public/register.html", form=form, closed=False, mode=mode,
                           require_docs=require_documents())


# --------------------------------------------------------------------------- super admin: organisations
def _org_metrics(since) -> dict[int, dict]:
    rows = db.session.query(
        Document.client_id,
        func.count(Document.id),
        func.sum(db.case((Document.status.in_(DocumentStatus.SUCCESSFUL), 1), else_=0)),
        func.sum(db.case((Document.status.in_(DocumentStatus.OPEN), 1), else_=0)),
        func.sum(db.case((Document.status.in_([DocumentStatus.FAILED, DocumentStatus.DEPOSIT_FAILED]), 1), else_=0)),
        func.max(Document.created_at),
    ).filter(Document.created_at >= since).group_by(Document.client_id).all()
    out = {}
    for cid, total, signed, open_, failed, last in rows:
        out[cid] = {"total": int(total), "signed": int(signed or 0), "open": int(open_ or 0),
                    "failed": int(failed or 0), "last": last,
                    "rate": round(int(signed or 0) * 100 / int(total), 1) if total else 0}
    return out


@bp.get("/organisations")
@roles_required(SUPER)
def organisations():
    days = int(request.args.get("days", 30)) if request.args.get("days", "30").isdigit() else 30
    since = utcnow() - timedelta(days=days)
    q = db.session.query(Client)
    if request.args.get("status"):
        q = q.filter(Client.status == request.args["status"])
    if request.args.get("q"):
        like = f"%{request.args['q']}%"
        q = q.filter(Client.name.ilike(like) | Client.code.ilike(like) | Client.contact_email.ilike(like))
    rows = q.order_by(Client.is_main.desc(), Client.status != OrgStatus.PENDING, Client.name).all()
    metrics = _org_metrics(since)
    users = dict(db.session.query(User.client_id, func.count(User.id)).group_by(User.client_id).all())
    counts = dict(db.session.query(Client.status, func.count(Client.id)).group_by(Client.status).all())
    totals = {"orgs": sum(counts.values()), "pending": counts.get("pending", 0), "active": counts.get("active", 0),
              "docs": sum(m["total"] for m in metrics.values()), "signed": sum(m["signed"] for m in metrics.values())}
    return render_template("web/organisations.html", rows=rows, metrics=metrics, users=users, totals=totals,
                           days=days, mode=registration_mode())


@bp.route("/organisations/new", methods=["GET", "POST"])
@roles_required(SUPER)
def organisation_new():
    form = request.form
    if request.method == "POST":
        name, admin_name = form.get("name", "").strip(), form.get("admin_name", "").strip()
        email = form.get("email", "").strip().lower()
        if len(name) < 2 or len(admin_name) < 2 or "@" not in email:
            flash("Organisation name, administrator name and e-mail are required.", "error")
        elif db.session.query(User.id).filter_by(email=email).first():
            flash("A user with that e-mail already exists.", "error")
        else:
            password = form.get("password") or new_secret(9)
            quota = int(form["quota"]) if form.get("quota", "").isdigit() else _default_quota()
            org, user = create_organisation(name=name, admin_name=admin_name, admin_email=email, password=password,
                                            status=OrgStatus.ACTIVE, self_registered=False, country=form.get("country"),
                                            sector=form.get("sector"), phone=form.get("phone"), quota=quota)
            mailer.send(to_email=email, to_name=admin_name, client=org, subject="Your CATICS-SIGN account",
                        kind="org_welcome", template="notice", heading=f"Welcome to CATICS-SIGN, {org.name}",
                        paragraphs=["An account was created for your organisation.", f"Sign in with {email}.",
                                    "You'll be asked to keep your password safe; change it after signing in."],
                        url=f"{urls.base_url()}/login", button="Sign in")
            db.session.commit()
            flash(f"{org.name} registered. Initial password for {email}: {password} – share it securely.", "success")
            return redirect(url_for("web.organisation_detail", oid=org.id))
    return render_template("web/organisation_new.html", form=form)


@bp.get("/organisations/<int:oid>")
@roles_required(SUPER)
def organisation_detail(oid):
    org = db.session.get(Client, oid) or abort(404)
    m30 = _org_metrics(utcnow() - timedelta(days=30)).get(org.id, {})
    mall = _org_metrics(utcnow() - timedelta(days=36500)).get(org.id, {})
    users = db.session.query(User).filter_by(client_id=org.id).order_by(User.email).all()
    recent = db.session.query(Document).filter_by(client_id=org.id).order_by(Document.created_at.desc()).limit(8).all()
    targets = db.session.query(DepositTarget).filter_by(client_id=org.id).all()
    alerts = db.session.query(Alert).filter_by(client_id=org.id, acknowledged=False).all()
    from ..models import OrgDocument

    kyb = db.session.query(OrgDocument).filter_by(client_id=org.id).order_by(OrgDocument.uploaded_at).all()
    return render_template("web/organisation_detail.html", org=org, m30=m30, mall=mall, users=users, recent=recent,
                           targets=targets, alerts=alerts, kyb=kyb)


@bp.post("/organisations/<int:oid>/delete")
@roles_required(SUPER)
def organisation_delete(oid):
    from ..services import purge

    org = db.session.get(Client, oid) or abort(404)
    if org.is_main:
        flash(f"{org.name} is the main organisation: it cannot be deleted.", "error")
        return redirect(url_for("web.organisation_detail", oid=oid))
    if (request.form.get("confirm_text") or "").strip().upper() != org.code.upper():
        flash(f"Type the organisation code {org.code} to confirm.", "error")
        return redirect(url_for("web.organisation_detail", oid=oid))
    out = purge.delete_organisation(org, actor=current_user.email)
    flash(f"{out['name']} was deleted with {out['documents']} document(s) and {out['users']} user(s).", "success")
    return redirect(url_for("web.organisations"))


@bp.post("/organisations/<int:oid>/<action>")
@roles_required(SUPER)
def organisation_action(oid, action):
    org = db.session.get(Client, oid) or abort(404)
    base = urls.base_url()
    if org.is_main and action in ("reject", "suspend"):
        flash(f"{org.name} is the main organisation: it cannot be suspended or rejected.", "error")
        return redirect(url_for("web.organisation_detail", oid=oid))
    if action == "approve":
        org.status, org.active, org.approved_at = OrgStatus.ACTIVE, True, utcnow()
        msg = f"{org.name} approved."
        if org.contact_email:
            mailer.send(to_email=org.contact_email, to_name=org.contact_name, client=org, kind="org_approved",
                        subject="Your organisation is approved", template="notice", heading="You're approved",
                        paragraphs=[f"{org.name} can now send documents for signature on CATICS-SIGN."],
                        url=f"{base}/login", button="Sign in")
    elif action == "reject":
        org.status, org.active = OrgStatus.REJECTED, False
        reason = (request.form.get("reason") or "").strip()[:1000]
        sent = _notify_rejection(org, reason) if ("notify" not in request.form or "on" in request.form.getlist("notify")) else []
        msg = f"{org.name} rejected." + (f" Notified: {', '.join(sent)}." if sent else "")
    elif action == "suspend":
        org.status, org.active = OrgStatus.SUSPENDED, False
        msg = f"{org.name} suspended: its users and API credentials are blocked."
    elif action == "reactivate":
        org.status, org.active = OrgStatus.ACTIVE, True
        msg = f"{org.name} reactivated."
    elif action == "quota":
        v = request.form.get("quota", "").strip()
        org.signature_quota = int(v) if v.isdigit() else None
        if request.form.get("reset_used") == "on":
            org.signatures_used = 0
        msg = "Quota updated."
    else:
        abort(400)
    audit.record(f"organisation.{action}", object_type="client", object_id=org.id, client_id=org.id,
                 details={"status": org.status, "quota": org.signature_quota})
    db.session.query(Alert).filter_by(dedupe_key=f"org_registration:{org.id}").update({"acknowledged": True})
    db.session.commit()
    flash(msg, "success")
    return redirect(request.referrer or url_for("web.organisation_detail", oid=oid))


def _notify_rejection(org: Client, reason: str) -> list[str]:
    """E-mail the people who registered the organisation that it was not approved."""
    from ..models import Setting, User

    to = {}
    if org.contact_email:
        to[org.contact_email.lower()] = org.contact_name
    for u in db.session.query(User).filter_by(client_id=org.id, role="org_admin"):
        to.setdefault(u.email.lower(), u.name)
    support = Setting.get("support_email") or next(
        (u.email for u in db.session.query(User).filter_by(role="superadmin", active=True)), None)
    paragraphs = [f"Thank you for registering {org.name}. After review, the registration was not approved, "
                  "so the account cannot be used to send documents."]
    if reason:
        paragraphs.append(f"Reason: {reason}")
    paragraphs.append(f"If you think this is a mistake or can provide the missing information, contact us at {support}."
                      if support else "If you think this is a mistake, reply to this e-mail.")
    for email, name in to.items():
        mailer.send(to_email=email, to_name=name, client=None, kind="org_rejected", lang=org.language,
                    subject="Your registration was not approved", template="notice",
                    heading="Your registration was not approved", paragraphs=paragraphs)
    return list(to)


# --------------------------------------------------------------------------- org settings (org admin)
@bp.route("/settings/organisation", methods=["GET", "POST"])
@roles_required(*ADMINS)
def org_settings():
    oid = current_user.client_id if not current_user.is_superadmin else (
        int(request.values["org"]) if request.values.get("org", "").isdigit() else None)
    if oid is None:
        return redirect(url_for("web.organisations"))
    org = db.session.get(Client, oid) or abort(404)
    secret = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "profile":
            f = request.form
            org.name = f.get("name", org.name).strip()[:200] or org.name
            org.contact_name, org.contact_email = f.get("contact_name") or None, f.get("contact_email") or None
            org.phone, org.country, org.sector = f.get("phone") or None, f.get("country") or None, f.get("sector") or None
            flash("Organisation profile saved.", "success")
        elif action == "rotate":
            secret = new_secret()
            org.secret_hash = hash_secret(secret)
            flash("New API secret issued. Copy it now – it won't be shown again.", "success")
        elif action == "webhook":
            org.webhook_secret = new_secret(24)
            flash("New webhook signing secret issued.", "success")
        elif action == "security":
            org.require_2fa = request.form.get("require_2fa") == "on"
            if org.require_2fa and not current_user.totp_enabled and not current_user.is_superadmin:
                flash("Two-step verification is now required. Set it up for your own account first.", "info")
            else:
                flash("Security settings saved.", "success")
        audit.record(f"organisation.settings_{action}", object_type="client", object_id=org.id, client_id=org.id)
        db.session.commit()
    return org_settings_page(org, secret=secret)


def org_settings_page(org: Client, secret: str | None = None, new_key: str | None = None):
    from ..models import ApiKey, OrgDocument

    signed_30 = db.session.query(func.count(Document.id)).filter(
        Document.client_id == org.id, Document.status.in_(DocumentStatus.SUCCESSFUL),
        Document.created_at >= utcnow() - timedelta(days=30)).scalar()
    keys = db.session.query(ApiKey).filter_by(client_id=org.id).order_by(ApiKey.revoked_at.isnot(None),
                                                                          ApiKey.created_at.desc()).all()
    docs = db.session.query(OrgDocument).filter_by(client_id=org.id).order_by(OrgDocument.uploaded_at.desc()).all()
    users = db.session.query(User).filter_by(client_id=org.id, active=True).all()
    with_2fa = sum(1 for u in users if u.totp_enabled)
    return render_template("web/org_settings.html", org=org, secret=secret, signed_30=signed_30,
                           base=urls.base_url(), keys=keys, new_key=new_key, docs=docs,
                           kinds=OrgDocument.KINDS, users_total=len(users), with_2fa=with_2fa)


# --------------------------------------------------------------------------- platform settings (super admin)
@bp.route("/platform/settings", methods=["GET", "POST"])
@roles_required(SUPER)
def platform_settings():
    if request.method == "POST" and request.form.get("action") == "remove_demo":
        from ..services import demo

        if request.form.get("confirm") != "on":
            flash("Tick the box to confirm.", "error")
            return redirect(url_for("web.platform_settings"))
        out = demo.remove(actor=current_user.email)
        msg = (f"Demo data removed: {out['documents']} document(s), {out['users']} user(s)"
               + (f", organisations {', '.join(out['organisations'])}" if out["organisations"] else "") + ".")
        if out["keptOrganisations"]:
            msg += f" Kept because they hold your own documents or users: {', '.join(out['keptOrganisations'])}."
        flash(msg, "success")
        return redirect(url_for("web.platform_settings"))
    if request.method == "POST" and request.form.get("action") == "public_url":
        raw = (request.form.get("public_url") or "").strip()
        value = urls.clean(raw if "://" in raw or not raw else f"https://{raw}")
        if raw and not value:
            flash("Enter an address like https://sign.your-company.com (no path).", "error")
        else:
            Setting.put(urls.OVERRIDE, value)
            audit.record("platform.public_url", details={"url": value or "automatic"})
            db.session.commit()
            flash(f"Links in e-mails and documents now use {urls.base_url()}." if value else
                  f"The address is detected automatically again (now {urls.base_url()}).", "success")
        return redirect(url_for("web.platform_settings"))
    if request.method == "POST":
        mode = request.form.get("registration_mode")
        if mode in ("open", "approval", "closed"):
            Setting.put("registration_mode", mode)
        q = request.form.get("default_org_quota", "").strip()
        Setting.put("default_org_quota", q if q.isdigit() else "")
        Setting.put("registration_documents", "1" if request.form.get("registration_documents") == "on" else "0")
        Setting.put("superadmin_2fa", "1" if request.form.get("superadmin_2fa") == "on" else "0")
        if request.form.get("default_language") in ("en", "fr"):
            Setting.put("default_language", request.form["default_language"])
        audit.record("platform.settings", details={"registration_mode": mode, "default_org_quota": q})
        db.session.commit()
        flash("Platform settings saved.", "success")
        return redirect(url_for("web.platform_settings"))
    from ..services import demo

    return render_template("web/platform_settings.html", mode=registration_mode(), demo=demo.preview(),
                           default_quota=Setting.get("default_org_quota", ""),
                           require_docs=Setting.get("registration_documents", "0") == "1",
                           superadmin_2fa=Setting.get("superadmin_2fa", "0") == "1",
                           default_language=Setting.get("default_language") or "en",
                           smtp=bool(current_app.config.get("SMTP_HOST")),
                           public_url=urls.base_url(), public_url_source=urls.source(),
                           public_url_override=Setting.get(urls.OVERRIDE) or "")

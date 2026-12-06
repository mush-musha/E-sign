"""Settings hub: e-mail (server, sender, notifications) and API & integrations (keys, OAuth client,
webhooks, delivery log, quick start)."""
from __future__ import annotations

import re
from urllib.parse import urlparse

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .. import audit
from ..extensions import db
from ..models import ApiKey, Client, MailConfig, WebhookDelivery, WebhookEndpoint, utcnow
from ..security import hash_secret, new_secret
from ..services import mailer, webhooks
from . import ADMINS, bp, check_owner, is_super, roles_required

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@bp.get("/settings")
@login_required
def settings_home():
    if current_user.is_superadmin:
        return redirect(url_for("web.platform_settings"))
    if current_user.is_admin:
        return redirect(url_for("web.org_settings"))
    if current_user.role == "auditor":
        return redirect(url_for("web.audit_log"))
    return redirect(url_for("web.account"))


def _target_org() -> Client | None:
    """Organisation being configured: the user's own, or ?org= for the super admin (None = platform)."""
    if is_super():
        oid = request.values.get("org", "")
        return (db.session.get(Client, int(oid)) or abort(404)) if oid.isdigit() else None
    return current_user.client


def _oq(org):
    return {"org": org.id} if is_super() and org else {}


# --------------------------------------------------------------------------- e-mail
def _read_server_form(cfg: MailConfig | None, client_id: int | None) -> MailConfig:
    f = request.form
    cfg = cfg or MailConfig(client_id=client_id)
    preset = f.get("preset", "")
    if preset in MailConfig.PRESETS and not f.get("host"):
        cfg.host, cfg.port, cfg.security = MailConfig.PRESETS[preset]
    else:
        cfg.host = (f.get("host") or "").strip()[:255]
        cfg.port = int(f["port"]) if (f.get("port") or "").isdigit() else 587
        cfg.security = f.get("security") if f.get("security") in ("starttls", "ssl", "none") else "starttls"
    cfg.username = (f.get("username") or "").strip()[:255] or None
    if f.get("password"):
        cfg.password = f["password"]
    elif f.get("clear_password") == "on":
        cfg.password = None
    cfg.from_email = (f.get("from_email") or "").strip()[:255]
    cfg.from_name = (f.get("from_name") or "").strip()[:120] or None
    cfg.enabled = f.get("enabled") == "on"
    return cfg


def _validate_server(cfg: MailConfig) -> str | None:
    if not cfg.host or not re.match(r"^[A-Za-z0-9.\-]+$", cfg.host):
        return "Enter the SMTP server name, e.g. smtp.gmail.com."
    if not 1 <= cfg.port <= 65535:
        return "The port must be between 1 and 65535."
    if not EMAIL.match(cfg.from_email or ""):
        return "Enter a valid From address."
    return None


def _server_dict(cfg: MailConfig) -> dict:
    return {"host": cfg.host, "port": cfg.port, "security": cfg.security, "user": cfg.username or "",
            "password": cfg.password or "", "from_email": cfg.from_email, "from_name": cfg.from_name}


@bp.route("/settings/email", methods=["GET", "POST"])
@roles_required(*ADMINS)
def email_settings():
    org = _target_org()
    cid = org.id if org else None
    cfg = db.session.query(MailConfig).filter(MailConfig.client_id == cid if cid else MailConfig.client_id.is_(None)).one_or_none()
    if request.method == "POST":
        action = request.form.get("action")
        if action in ("server", "test"):
            if org is not None and request.form.get("use_own") != "on" and action == "server":
                if cfg is not None:
                    cfg.enabled = False
                audit.record("settings.email_server", object_type="client", object_id=cid, client_id=cid,
                             details={"own_server": False})
                db.session.commit()
                flash("E-mails now go through the platform mail server.", "success")
                return redirect(url_for("web.email_settings", **_oq(org)))
            new = _read_server_form(cfg, cid)
            if org is not None and action == "server":
                new.enabled = True
            err = _validate_server(new)
            if err:
                db.session.rollback()
                flash(err, "error")
                return redirect(url_for("web.email_settings", **_oq(org)))
            if action == "test":
                to = (request.form.get("test_to") or current_user.email).strip()
                ok, error = mailer.test_send(_server_dict(new), to)
                new.last_test_at, new.last_test_ok, new.last_error = utcnow(), ok, error
                db.session.add(new)
                db.session.commit()
                flash(f"Test e-mail sent to {to}. Check the inbox (and spam folder)." if ok
                      else f"The test failed: {error}", "success" if ok else "error")
            else:
                db.session.add(new)
                audit.record("settings.email_server", object_type="client" if cid else "platform", object_id=cid,
                             client_id=cid, details={"host": new.host, "port": new.port, "enabled": new.enabled})
                db.session.commit()
                flash("Mail server saved. Send a test e-mail to check it.", "success")
        elif action == "retries" and org is None and is_super():
            from ..services import delivery

            values = delivery.save(request.form)
            audit.record("settings.delivery_retries", object_type="platform", details=values)
            db.session.commit()
            flash("Retry settings saved. " + delivery.describe(values), "success")
        elif action == "sender" and org is not None:
            f = request.form
            reply = (f.get("reply_to") or "").strip()
            if reply and not EMAIL.match(reply):
                flash("The reply-to address is not a valid e-mail.", "error")
                return redirect(url_for("web.email_settings", **_oq(org)))
            org.email_sender_name = (f.get("email_sender_name") or "").strip()[:120] or None
            org.reply_to = reply or None
            org.email_footer = (f.get("email_footer") or "").strip()[:1000] or None
            if f.get("language") in ("en", "fr"):
                org.language = f["language"]
            org.notification_options = {k: f.get(k) == "on" for k in
                                        ("sender_on_view", "sender_on_sign", "completed_copy", "attach_pdf")}
            audit.record("settings.email_sender", object_type="client", object_id=org.id, client_id=org.id)
            db.session.commit()
            flash("E-mail preferences saved.", "success")
        return redirect(url_for("web.email_settings", **_oq(org)))
    active = mailer.server_for(cid)
    platform = db.session.query(MailConfig).filter(MailConfig.client_id.is_(None)).one_or_none()
    env_host = current_app.config.get("SMTP_HOST")
    from ..models import EmailMessage

    rq = db.session.query(EmailMessage)
    if cid:
        rq = rq.filter(EmailMessage.client_id == cid)
    recent = rq.order_by(EmailMessage.id.desc()).limit(5).all()
    from ..services import delivery

    retry = delivery.config() if org is None and is_super() else None
    return render_template("web/email_settings.html", org=org, cfg=cfg, active=active, platform=platform,
                           env_host=env_host, presets=MailConfig.PRESETS, recent=recent,
                           prefs=org.notifications if org else None, retry=retry,
                           retry_text=delivery.describe(retry) if retry else "")


# --------------------------------------------------------------------------- API & integrations
def _valid_url(url: str) -> str | None:
    p = urlparse(url)
    if p.scheme not in ("https", "http") or not p.netloc:
        return "Enter a full URL starting with https://"
    if p.scheme == "http" and not current_app.config.get("DEBUG") and not current_app.config.get("TESTING") \
            and p.hostname not in ("localhost", "127.0.0.1"):
        return "Use https:// for webhook URLs."
    return None


@bp.route("/settings/api", methods=["GET", "POST"])
@roles_required(*ADMINS)
def api_settings(new_key: str | None = None, secret: str | None = None):
    org = _target_org()
    if org is None:
        flash("Open an organisation to manage its API access.", "info")
        return redirect(url_for("web.organisations"))
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        if action == "key":
            name = (f.get("name") or "").strip()[:120] or "API key"
            prefix = new_secret(6).replace("-", "x").replace("_", "y")[:8].lower()
            raw = new_secret(24)
            key = ApiKey(client_id=org.id, name=name, prefix=prefix, secret_hash=hash_secret(raw),
                         created_by_id=current_user.id)
            days = f.get("expires_days", "")
            if days.isdigit() and int(days) > 0:
                from datetime import timedelta

                key.expires_at = utcnow() + timedelta(days=int(days))
            db.session.add(key)
            audit.record("api_key.created", object_type="api_key", object_id=prefix, client_id=org.id,
                         details={"name": name})
            db.session.commit()
            new_key = f"csk_{prefix}_{raw}"
            flash("API key created. Copy it now – it won't be shown again.", "success")
        elif action == "rotate":
            secret = new_secret()
            org.secret_hash = hash_secret(secret)
            audit.record("organisation.settings_rotate", object_type="client", object_id=org.id, client_id=org.id)
            db.session.commit()
            flash("New client secret issued. Copy it now – it won't be shown again.", "success")
        elif action == "webhook_secret":
            org.webhook_secret = new_secret(24)
            audit.record("organisation.settings_webhook", object_type="client", object_id=org.id, client_id=org.id)
            db.session.commit()
            flash("New webhook signing secret issued. Update your receivers.", "success")
        elif action == "endpoint":
            url = (f.get("url") or "").strip()[:1000]
            err = _valid_url(url)
            if err:
                flash(err, "error")
            else:
                events = [e for e in f.getlist("events") if e in WebhookEndpoint.EVENTS]
                ep = WebhookEndpoint(client_id=org.id, url=url, description=(f.get("description") or "").strip()[:200] or None,
                                     events=events if len(events) < len(WebhookEndpoint.EVENTS) else [],
                                     created_by_id=current_user.id)
                db.session.add(ep)
                db.session.flush()
                audit.record("webhook.created", object_type="webhook", object_id=ep.id, client_id=org.id,
                             details={"url": url, "events": events})
                db.session.commit()
                flash("Webhook added. Send a test event to check it.", "success")
        if new_key is None and secret is None:
            return redirect(url_for("web.api_settings", **_oq(org)))
    keys = db.session.query(ApiKey).filter_by(client_id=org.id).order_by(ApiKey.revoked_at.isnot(None),
                                                                          ApiKey.created_at.desc()).all()
    endpoints = db.session.query(WebhookEndpoint).filter_by(client_id=org.id).order_by(WebhookEndpoint.id).all()
    deliveries = db.session.query(WebhookDelivery).filter_by(client_id=org.id).order_by(
        WebhookDelivery.id.desc()).limit(15).all()
    return render_template("web/api_settings.html", org=org, keys=keys, endpoints=endpoints, deliveries=deliveries,
                           events=WebhookEndpoint.EVENTS, new_key=new_key, secret=secret,
                           base=current_app.config["PUBLIC_BASE_URL"])


@bp.post("/settings/api/webhooks/<int:wid>/<action>")
@roles_required(*ADMINS)
def webhook_action(wid, action):
    ep = db.session.get(WebhookEndpoint, wid) or abort(404)
    check_owner(ep.client_id)
    if action == "test":
        ok = webhooks.ping(ep)
        flash("Test event delivered." if ok else "The test event was not accepted – see the delivery log.",
              "success" if ok else "error")
    elif action in ("pause", "resume"):
        ep.active = action == "resume"
        db.session.commit()
        flash("Webhook paused." if action == "pause" else "Webhook active again.", "success")
    elif action == "delete":
        db.session.query(WebhookDelivery).filter_by(endpoint_id=ep.id).update({"endpoint_id": None})
        audit.record("webhook.deleted", object_type="webhook", object_id=ep.id, client_id=ep.client_id,
                     details={"url": ep.url})
        db.session.delete(ep)
        db.session.commit()
        flash("Webhook deleted.", "success")
    else:
        abort(400)
    return redirect(url_for("web.api_settings", **({"org": ep.client_id} if is_super() else {})))


# --------------------------------------------------------------------------- SMS & WhatsApp (platform)
@bp.route("/settings/sms", methods=["GET", "POST"])
@roles_required("superadmin")
def sms_settings():
    from ..models import SmsConfig, SmsMessage
    from ..services import sms

    cfg = db.session.query(SmsConfig).first()
    if request.method == "POST":
        f = request.form
        cfg = cfg or SmsConfig()
        cfg.provider = f.get("provider") if f.get("provider") in SmsConfig.PROVIDERS else "log"
        cfg.enabled = f.get("enabled") == "on"
        cfg.account = (f.get("account") or "").strip()[:255] or None
        if f.get("secret"):
            cfg.secret = f["secret"].strip()
        cfg.sender = (f.get("sender") or "").strip()[:40] or None
        cfg.whatsapp_from = (f.get("whatsapp_from") or "").strip()[:40] or None
        cfg.sandbox = f.get("sandbox") == "on"
        cfg.http_url = (f.get("http_url") or "").strip()[:500] or None
        if f.get("http_headers") is not None and f.get("http_headers").strip() != "••••":
            cfg.http_headers = f.get("http_headers").strip() or None
        cfg.http_body = (f.get("http_body") or "").strip() or None
        dc = (f.get("default_country") or "+228").strip()
        cfg.default_country = dc if re.fullmatch(r"\+\d{1,4}", dc) else "+228"
        if cfg.provider == "http" and cfg.http_url and not cfg.http_url.startswith(("https://", "http://")):
            flash("The gateway URL must start with https://", "error")
            db.session.rollback()
            return redirect(url_for("web.sms_settings"))
        db.session.add(cfg)
        if f.get("action") == "test":
            ok, error = sms.test_send(cfg, f.get("test_to", ""), f.get("test_channel", "sms"))
            cfg.last_test_at, cfg.last_test_ok, cfg.last_error = utcnow(), ok, error
            db.session.commit()
            flash("Test message sent." if ok else f"The test failed: {error}", "success" if ok else "error")
        else:
            audit.record("settings.sms", object_type="platform", details={"provider": cfg.provider, "enabled": cfg.enabled})
            db.session.commit()
            flash("SMS settings saved.", "success")
        return redirect(url_for("web.sms_settings"))
    recent = db.session.query(SmsMessage).order_by(SmsMessage.id.desc()).limit(10).all()
    return render_template("web/sms_settings.html", cfg=cfg, providers=SmsConfig.PROVIDERS, recent=recent)


# --------------------------------------------------------------------------- system health
@bp.get("/settings/health")
@roles_required("superadmin")
def system_health():
    from ..services import health

    items = health.checks()
    groups = {}
    for i in items:
        groups.setdefault(i["group"], []).append(i)
    return render_template("web/system_health.html", groups=groups, summary=health.summary(items),
                           backups=health.backups())


# --------------------------------------------------------------------------- timestamps & long-term validity
@bp.route("/settings/signatures", methods=["GET", "POST"])
@roles_required("superadmin")
def signature_settings():
    from ..models import Setting
    from ..security import encrypt_bytes
    from ..services import jobs, ltv

    if request.method == "POST":
        f = request.form
        action = f.get("action", "save")
        if action in ("save", "test"):
            preset = f.get("preset", "")
            url = ltv.TSA_PRESETS[preset][1] if preset in ltv.TSA_PRESETS else (f.get("tsa_url") or "").strip()
            if preset == "none":
                url = ""
            if url and not url.startswith(("https://", "http://")):
                flash("The timestamp address must start with http:// or https://", "error")
                return redirect(url_for("web.signature_settings"))
            Setting.put("tsa_url", url[:500])
            Setting.put("signature_level", f.get("level") if f.get("level") in ltv.LEVELS else "LTA")
            Setting.put("tsa_username", (f.get("tsa_username") or "").strip()[:200])
            if f.get("tsa_password"):
                Setting.put("tsa_password", encrypt_bytes(f["tsa_password"].encode()).decode())
            elif not f.get("tsa_username"):
                Setting.put("tsa_password", "")
            audit.record("settings.signatures", object_type="platform",
                         details={"tsa": url, "level": Setting.get("signature_level")})
            db.session.commit()
            if action == "test":
                ok, info = ltv.test_timestamp()
                Setting.put("tsa_last_test", json_dumps({"at": utcnow().isoformat(), "ok": ok, "info": info}))
                db.session.commit()
                flash(f"The timestamp authority answered: {info}" if ok else f"The test failed: {info}",
                      "success" if ok else "error")
            else:
                flash("Signature settings saved.", "success")
        elif action == "upgrade":
            if ltv.timestamper() is None:
                flash("Choose a timestamp authority first.", "error")
            else:
                jobs.submit(ltv.renew_due, 500, upgrade=True)
                audit.record("ltv.upgrade_started", object_type="platform")
                db.session.commit()
                flash("Older documents are being brought to long-term validity in the background. "
                      "Refresh this page to follow the counts.", "success")
        return redirect(url_for("web.signature_settings"))
    import json

    url = ltv.tsa_url()
    preset = next((k for k, (_, u) in ltv.TSA_PRESETS.items() if u == url), "custom" if url else "none")
    try:
        last_test = json.loads(Setting.get("tsa_last_test") or "null")
    except ValueError:
        last_test = None
    return render_template("web/signature_settings.html", url=url, preset=preset, presets=ltv.TSA_PRESETS,
                           level=ltv.level(), levels=ltv.LEVELS, stats=ltv.stats(), last_test=last_test,
                           username=Setting.get("tsa_username") or "", has_password=bool(Setting.get("tsa_password")),
                           env_url=current_app.config.get("TSA_URL"), renew_days=current_app.config["LTV_RENEW_DAYS"])


def json_dumps(value) -> str:
    import json

    return json.dumps(value)


# --------------------------------------------------------------------------- monitoring & alerts
@bp.route("/settings/monitoring", methods=["GET", "POST"])
@roles_required("superadmin")
def monitoring():
    from ..models import Alert, ErrorEvent
    from ..services import alerts, sms

    cfg = alerts.config()
    if request.method == "POST":
        f = request.form
        action = f.get("action", "save")
        if action == "save":
            emails = [e.strip().lower() for e in re.split(r"[,\s;]+", f.get("emails", "")) if e.strip()]
            bad = [e for e in emails if not EMAIL.match(e)]
            if bad:
                flash(f"Not an e-mail address: {', '.join(bad)}", "error")
                return redirect(url_for("web.monitoring"))
            phones = []
            for p in re.split(r"[,;\n]+", f.get("phones", "")):
                if p.strip():
                    n = sms.normalize(p.strip())
                    if n is None:
                        flash(f"Not a phone number: {p.strip()}", "error")
                        return redirect(url_for("web.monitoring"))
                    phones.append(n)
            sev = lambda v, d: v if v in alerts.SEVERITY else d  # noqa: E731
            alerts.save_config({
                "emails": emails, "phones": phones,
                "min_severity": sev(f.get("min_severity"), "warning"),
                "sms_severity": sev(f.get("sms_severity"), "critical"),
                "org_admins": f.get("org_admins") == "on", "errors": f.get("errors") == "on",
                "max_per_hour": max(1, min(int(f.get("max_per_hour") or 20), 500)) if str(f.get("max_per_hour") or "20").isdigit() else 20,
            })
            audit.record("settings.monitoring", object_type="platform", details={"emails": len(emails), "phones": len(phones)})
            db.session.commit()
            flash("Alert settings saved.", "success")
        elif action == "test":
            a = alerts.raise_alert(f"test:{utcnow().isoformat()}", f.get("severity") if f.get("severity") in alerts.SEVERITY else "warning",
                                   "Test alert from Settings › Monitoring. If you received this, alerts reach you.",
                                   kind="test")
            flash(f"Test alert sent to: {a.notified_to}" if a is not None and a.notified_to else
                  "Test alert stored, but nobody was notified – check the recipients and minimum level.",
                  "success" if a is not None and a.notified_to else "error")
        elif action == "run":
            n = alerts.run_checks(force=True)
            alerts.check_worker()
            flash(f"Checks done: {n} new alert(s).", "success")
        elif action == "resolve" and f.get("error_id", "").isdigit():
            ev = db.session.get(ErrorEvent, int(f["error_id"]))
            if ev is not None:
                ev.resolved = True
                audit.record("monitoring.error_resolved", object_type="error", object_id=ev.id)
                db.session.commit()
                flash("Marked as fixed. You will be alerted if it happens again.", "success")
        return redirect(url_for("web.monitoring"))
    errors = db.session.query(ErrorEvent).order_by(ErrorEvent.resolved, ErrorEvent.last_seen.desc()).limit(30).all()
    recent = db.session.query(Alert).order_by(Alert.created_at.desc()).limit(8).all()
    return render_template("web/monitoring.html", cfg=cfg, errors=errors, recent=recent,
                           default_emails=alerts.platform_emails({**cfg, "emails": []}),
                           sentry=bool(current_app.config.get("SENTRY_DSN")), sms_on=sms.available(),
                           health_url=f"{current_app.config['PUBLIC_BASE_URL']}/api/v1/health")

"""Alerts and monitoring.

`raise_alert()` stores an alert (once per dedupe key) and tells the right people straight away
by e-mail, and by SMS for critical ones. `run_checks()` (worker, every few minutes) and
`watchdog()` (web process, watches the worker itself) raise alerts for problems that would
otherwise only be noticed by a customer: e-mails or SMS failing, signing failing, disk filling
up, backups missing, webhooks failing, the worker stopped, unexpected application errors.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import traceback as tb
from datetime import timedelta

from flask import current_app, has_request_context, request

from ..extensions import db
from ..models import Alert, ErrorEvent, Setting, User, utcnow

SEVERITY = {"info": 0, "warning": 1, "critical": 2}
DEFAULTS = {"emails": [], "phones": [], "min_severity": "warning", "sms_severity": "critical",
            "org_admins": True, "max_per_hour": 20, "errors": True}
CHECK_EVERY = timedelta(minutes=5)


# --------------------------------------------------------------------------- configuration
def config() -> dict:
    try:
        saved = json.loads(Setting.get("alert_config") or "{}")
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save_config(values: dict) -> None:
    Setting.put("alert_config", json.dumps({k: v for k, v in values.items() if k in DEFAULTS}))


def platform_emails(cfg: dict | None = None) -> list[str]:
    cfg = cfg or config()
    if cfg["emails"]:
        return cfg["emails"]
    return [u.email for u in db.session.query(User).filter_by(role="superadmin", active=True)]


# --------------------------------------------------------------------------- raising
def raise_alert(dedupe_key: str, severity: str, message: str, kind: str | None = None,
                client_id: int | None = None, notify: bool = True, platform: bool = False,
                link: str | None = None) -> Alert | None:
    """platform=True: also tell the platform's alert recipients about an organisation's alert.
    link: page the notification e-mail opens (default: the Alerts page)."""
    """Store an alert unless one with the same key exists, then notify. Never raises."""
    alert = None
    try:
        if db.session.query(Alert.id).filter_by(dedupe_key=dedupe_key[:120]).first():
            return None
        alert = Alert(kind=(kind or dedupe_key.split(":")[0])[:40], severity=severity, message=message,
                      dedupe_key=dedupe_key[:120], client_id=client_id)
        db.session.add(alert)
        db.session.commit()
    except Exception:  # noqa: BLE001 - alerts must never break the caller
        db.session.rollback()
        current_app.logger.exception("could not store alert")
        alert = None
    current_app.logger.warning("ALERT [%s] %s", severity, message)
    if alert is not None and notify:
        try:
            _notify(alert, platform=platform, link=link)
        except Exception:  # noqa: BLE001
            db.session.rollback()
            current_app.logger.exception("could not send alert notification")
    return alert


def _notify(alert: Alert, platform: bool = False, link: str | None = None) -> None:
    cfg = config()
    level = SEVERITY.get(alert.severity, 1)
    if level < SEVERITY.get(cfg["min_severity"], 1):
        return
    hour_ago = utcnow() - timedelta(hours=1)
    sent_recently = db.session.query(Alert).filter(Alert.notified_at > hour_ago,
                                                   Alert.notified_to != "suppressed").count()
    if sent_recently >= int(cfg["max_per_hour"] or 20):
        alert.notified_to, alert.notified_at = "suppressed", utcnow()
        db.session.commit()
        return

    from ..models import Client
    from . import mailer, sms

    emails: list[str] = []
    org = db.session.get(Client, alert.client_id) if alert.client_id else None
    if org is None or platform or level >= SEVERITY["critical"]:
        emails += platform_emails(cfg)
    if org is not None and cfg["org_admins"]:
        emails += [u.email for u in db.session.query(User).filter_by(client_id=org.id, role="org_admin", active=True)]
    emails = list(dict.fromkeys(e for e in emails if e))
    base = current_app.config["PUBLIC_BASE_URL"]
    url = link
    label = {"critical": "Critical", "warning": "Warning", "info": "Info"}.get(alert.severity, alert.severity)
    for to in emails:
        mailer.send(to_email=to, to_name=None, subject=f"[CATICS-SIGN] {label}: {alert.message[:80]}",
                    template="notice", kind="alert", client=None,
                    heading=f"{label} alert", paragraphs=[alert.message,
                                                          f"Raised {alert.created_at:%Y-%m-%d %H:%M} UTC."],
                    url=url or f"{base}/alerts", button="Open" if url else "Open alerts")
    phones = []
    if level >= SEVERITY.get(cfg["sms_severity"], 2) and (org is None or level >= SEVERITY["critical"]):
        phones = [p for p in cfg["phones"] if p]
        for p in phones:
            sms.send(to=p, body=f"CATICS-SIGN {label}: {alert.message[:300]}", kind="alert")
    alert.notified_at = utcnow()
    alert.notified_to = ", ".join(emails + phones)[:2000] or None
    db.session.commit()


# --------------------------------------------------------------------------- errors
def record_error(exc: BaseException) -> None:
    """Group an unexpected exception by type and code location; alert on the first one."""
    try:
        frames = tb.extract_tb(exc.__traceback__)
        own = [f for f in frames if "/app/" in f.filename.replace("\\", "/")] or frames
        where = f"{own[-1].filename.split('/app/')[-1]}:{own[-1].lineno} in {own[-1].name}" if own else "?"
        fp = hashlib.sha256(f"{type(exc).__name__}|{where}".encode()).hexdigest()
        path = request.path[:300] if has_request_context() else None
        text = "".join(tb.format_exception(type(exc), exc, exc.__traceback__))[-8000:]
        db.session.rollback()
        ev = db.session.query(ErrorEvent).filter_by(fingerprint=fp).one_or_none()
        new = ev is None or ev.resolved
        if ev is None:
            ev = ErrorEvent(fingerprint=fp, exc_type=type(exc).__name__[:120], location=where[:300], count=0)
            db.session.add(ev)
        ev.count = (ev.count or 0) + 1
        ev.message, ev.path, ev.traceback, ev.last_seen, ev.resolved = str(exc)[:2000], path, text, utcnow(), False
        db.session.commit()
        if new and config()["errors"]:
            raise_alert(f"app_error:{fp[:16]}:{ev.count}", "warning",
                        f"Application error {ev.exc_type} at {where}" + (f" (page {path})" if path else "")
                        + f": {str(exc)[:200]}", kind="app_error")
    except Exception:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.exception("could not record error")


def init_app(app) -> None:
    """Record unhandled exceptions, and start Sentry when SENTRY_DSN is set."""
    from flask import got_request_exception

    def _on_exception(sender, exception, **extra):
        record_error(exception)

    got_request_exception.connect(_on_exception, app, weak=False)

    dsn = app.config.get("SENTRY_DSN")
    if dsn:
        try:
            import sentry_sdk

            sentry_sdk.init(dsn=dsn, traces_sample_rate=0.0, send_default_pii=False,
                            environment=app.config.get("SENTRY_ENVIRONMENT") or "production")
        except Exception:  # noqa: BLE001
            app.logger.warning("SENTRY_DSN is set but sentry-sdk could not start")

    @app.after_request
    def _watch(resp):
        if not app.config.get("TESTING"):
            watchdog()
        return resp


# --------------------------------------------------------------------------- periodic checks
_last_watch = {"t": 0.0}
_watch_lock = threading.Lock()


def watchdog() -> None:
    """From the web process, at most every 5 minutes: is the worker still running?"""
    now = time.monotonic()
    with _watch_lock:
        if now - _last_watch["t"] < CHECK_EVERY.total_seconds():
            return
        _last_watch["t"] = now
    from . import jobs

    jobs.submit(check_worker)


def check_worker() -> bool:
    from .health import _age

    beat = Setting.get("worker_heartbeat")
    age = _age(beat)
    if age is not None and age > timedelta(minutes=10):
        raise_alert(f"worker_down:{beat[:16]}", "critical",
                    f"The background worker has not run for {int(age.total_seconds() // 60)} minutes: scheduled "
                    "sending, reminders and retries are stopped. Restart it: docker compose restart worker",
                    kind="worker_down")
        return False
    return True


def run_checks(force: bool = False) -> int:
    """Called by the scheduler; runs at most every 5 minutes. Returns the number of new alerts."""
    from .health import _age

    if not force:
        age = _age(Setting.get("monitor_last_run"))
        if age is not None and age < CHECK_EVERY:
            return 0
    Setting.put("monitor_last_run", utcnow().isoformat())
    db.session.commit()
    before = db.session.query(Alert).count()
    for check in (_check_disk, _check_email, _check_sms, _check_signing, _check_webhooks, _check_backups):
        try:
            check()
        except Exception:  # noqa: BLE001
            db.session.rollback()
            current_app.logger.exception("monitor check %s failed", check.__name__)
    return db.session.query(Alert).count() - before


def _bucket(hours: int = 1) -> str:
    now = utcnow()
    return f"{now:%Y%m%d}{now.hour // hours:02d}"


def _check_disk() -> None:
    store = current_app.config.get("STORAGE_DIR") or "."
    du = shutil.disk_usage(store if os.path.isdir(store) else ".")
    free = du.free / du.total * 100
    if free < 5:
        raise_alert(f"disk_low:critical:{_bucket(6)}", "critical",
                    f"Disk almost full: {du.free / 1e9:.1f} GB free ({free:.0f} %). Signing and uploads will fail "
                    "when it is full.", kind="disk_low")
    elif free < 10:
        raise_alert(f"disk_low:warning:{utcnow():%Y%m%d}", "warning",
                    f"Disk space is low: {du.free / 1e9:.1f} GB free ({free:.0f} %).", kind="disk_low")


def _check_email() -> None:
    from ..models import EmailMessage

    since = utcnow() - timedelta(hours=1)
    failed = db.session.query(EmailMessage).filter(EmailMessage.status == "failed",
                                                   EmailMessage.created_at > since)
    n = failed.count()
    if n >= 3:
        last = failed.order_by(EmailMessage.id.desc()).first()
        raise_alert(f"email_failing:{_bucket()}", "critical" if n >= 10 else "warning",
                    f"{n} e-mails failed to send in the last hour. Last error: {(last.error or '')[:200]}",
                    kind="email_failing")


def _check_sms() -> None:
    from ..models import SmsMessage

    since = utcnow() - timedelta(hours=1)
    failed = db.session.query(SmsMessage).filter(SmsMessage.status == "failed", SmsMessage.created_at > since)
    n = failed.count()
    if n >= 3:
        last = failed.order_by(SmsMessage.id.desc()).first()
        raise_alert(f"sms_failing:{_bucket()}", "warning",
                    f"{n} SMS / WhatsApp messages failed in the last hour. Last error: {(last.error or '')[:200]}",
                    kind="sms_failing")


def _check_signing() -> None:
    from ..models import Document, DocumentStatus

    since = utcnow() - timedelta(hours=1)
    n = db.session.query(Document).filter(Document.status == DocumentStatus.FAILED,
                                          Document.created_at > since).count()
    if n >= 3:
        raise_alert(f"signing_failing:{_bucket()}", "critical",
                    f"{n} documents failed to sign in the last hour. Check the signing certificate and the "
                    "timestamp authority.", kind="signing_failing")


def _check_webhooks() -> None:
    from sqlalchemy import func

    from ..models import WebhookDelivery, WebhookEndpoint

    since = utcnow() - timedelta(hours=1)
    rows = db.session.query(WebhookDelivery.endpoint_id, func.count(WebhookDelivery.id)).filter(
        WebhookDelivery.created_at > since, WebhookDelivery.ok.is_(False),
        WebhookDelivery.endpoint_id.isnot(None)).group_by(WebhookDelivery.endpoint_id).all()
    for endpoint_id, n in rows:
        if n < 5:
            continue
        ep = db.session.get(WebhookEndpoint, endpoint_id)
        if ep is None:
            continue
        raise_alert(f"webhook_failing:{ep.id}:{utcnow():%Y%m%d}", "warning",
                    f"Webhook {ep.url[:120]} failed {n} times in the last hour.", kind="webhook_failing",
                    client_id=ep.client_id)


def _check_backups() -> None:
    from .health import _age, backups

    b = backups()
    if not b["readable"]:
        return  # no backup service (development) – shown on the health page instead
    age = _age(b["last"])
    if age is None or age > timedelta(hours=30):
        raise_alert(f"backup_missing:{utcnow():%Y%m%d}", "critical",
                    "No backup in the last 30 hours. Check the backup container: docker compose logs backup",
                    kind="backup_missing")

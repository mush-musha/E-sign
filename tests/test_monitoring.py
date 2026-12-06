"""Monitoring: alert notifications, periodic checks, error tracking, bounces."""
import smtplib
from datetime import timedelta

from app.extensions import db
from app.models import Alert, Document, EmailMessage, ErrorEvent, Setting, SmsConfig, SmsMessage, User, utcnow
from app.services import alerts, mailer

from .test_features_v3 import _org_admin, _tok
from .test_tenancy import csrf, login


def test_alert_emails_super_admins_and_sms_for_critical(app):
    db.session.add(SmsConfig(provider="log", enabled=True))
    alerts.save_config({**alerts.DEFAULTS, "phones": ["+22890000000"]})
    db.session.commit()
    a = alerts.raise_alert("x:1", "warning", "Something is off")
    assert "admin@test.local" in a.notified_to
    assert db.session.query(EmailMessage).filter_by(kind="alert", to_email="admin@test.local").count() == 1
    assert db.session.query(SmsMessage).filter_by(kind="alert").count() == 0
    alerts.raise_alert("x:2", "critical", "Down!")
    assert db.session.query(SmsMessage).filter_by(kind="alert", to_phone="+22890000000").count() == 1
    assert alerts.raise_alert("x:2", "critical", "Down!") is None  # deduplicated


def test_hourly_limit_and_min_severity(app):
    alerts.save_config({**alerts.DEFAULTS, "max_per_hour": 2, "min_severity": "warning"})
    db.session.commit()
    alerts.raise_alert("i:1", "info", "fyi")
    assert db.session.query(EmailMessage).filter_by(kind="alert").count() == 0
    for i in range(3):
        alerts.raise_alert(f"w:{i}", "warning", f"w{i}")
    last = db.session.query(Alert).filter_by(dedupe_key="w:2").one()
    assert last.notified_to == "suppressed"
    assert db.session.query(EmailMessage).filter_by(kind="alert").count() == 2


def test_org_alert_goes_to_org_admins(app, api_client):
    _, boss, org = _org_admin(app, api_client)
    alerts.raise_alert("dep:1", "warning", "Deposit failed", client_id=org.id)
    assert db.session.query(EmailMessage).filter_by(kind="alert", to_email=boss.email).count() == 1
    assert db.session.query(EmailMessage).filter_by(kind="alert", to_email="admin@test.local").count() == 0


def test_periodic_checks(app, api_client):
    cid, _ = api_client
    for i in range(3):
        db.session.add(EmailMessage(to_email=f"a{i}@x.tg", subject="s", body_text="b", body_html="b", kind="k",
                                    status="failed", error="SMTPServerDisconnected"))
    db.session.commit()
    assert alerts.run_checks(force=True) >= 1
    assert db.session.query(Alert).filter_by(kind="email_failing").count() == 1
    assert alerts.run_checks() == 0  # throttled: at most every 5 minutes

    Setting.put("worker_heartbeat", (utcnow() - timedelta(minutes=30)).isoformat())
    db.session.commit()
    assert alerts.check_worker() is False
    assert db.session.query(Alert).filter_by(kind="worker_down", severity="critical").count() == 1


def test_unexpected_error_is_recorded_and_alerted(app):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.get("/boom-test")
    def boom():
        raise ZeroDivisionError("division by zero")

    c = app.test_client()
    assert c.get("/boom-test").status_code == 500
    assert c.get("/boom-test").status_code == 500
    ev = db.session.query(ErrorEvent).one()
    assert ev.exc_type == "ZeroDivisionError" and ev.count == 2 and ev.path == "/boom-test"
    assert db.session.query(Alert).filter_by(kind="app_error").count() == 1  # one alert, not one per hit

    login(c, "admin@test.local", "password1234")
    page = c.get("/settings/monitoring")
    assert b"ZeroDivisionError" in page.data
    c.post("/settings/monitoring", data={"_csrf": csrf(c, "/settings/monitoring"), "action": "resolve",
                                         "error_id": str(ev.id)})
    db.session.refresh(ev)
    assert ev.resolved


def test_monitoring_settings_and_test_alert(client):
    login(client, "admin@test.local", "password1234")
    r = client.post("/settings/monitoring", data={"_csrf": csrf(client, "/settings/monitoring"), "action": "save",
                                                  "emails": "ops@catics.tg, cto@catics.tg", "phones": "90 00 00 01",
                                                  "min_severity": "warning", "sms_severity": "critical",
                                                  "max_per_hour": "10", "org_admins": "on", "errors": "on"},
                    follow_redirects=True)
    assert b"Alert settings saved" in r.data
    cfg = alerts.config()
    assert cfg["emails"] == ["ops@catics.tg", "cto@catics.tg"] and cfg["phones"] == ["+22890000001"]
    r = client.post("/settings/monitoring", data={"_csrf": csrf(client, "/settings/monitoring"), "action": "test",
                                                  "severity": "warning"}, follow_redirects=True)
    assert b"ops@catics.tg" in r.data


def test_bounced_email_tells_the_sender(app, api_client, monkeypatch):
    from app.models import MailConfig
    from app.services import agreements

    c, boss, org = _org_admin(app, api_client)
    db.session.add(MailConfig(client_id=None, host="smtp.test", port=587, security="starttls",
                              from_email="no-reply@catics.tg", enabled=True))
    db.session.commit()

    def refuse(server_cfg, mime):
        if "nobody@" in mime["To"]:
            raise smtplib.SMTPRecipientsRefused({"nobody@bad.tg": (550, b"No such user")})

    monkeypatch.setattr(mailer, "_smtp_send", refuse)
    doc = agreements.create(org, pdf=__import__("tests.conftest", fromlist=["make_pdf"]).make_pdf(1), title="Offer",
                            recipients=[{"name": "Nobody", "email": "nobody@bad.tg"}], sender=boss)
    msg = db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").one()
    assert msg.status == "bounced"
    notice = db.session.query(EmailMessage).filter_by(kind="bounce", to_email=boss.email).one()
    assert "nobody@bad.tg" in notice.body_text
    assert db.session.query(Alert).filter_by(kind="email_bounced", client_id=org.id).count() == 1

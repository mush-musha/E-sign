"""Configurable retries for e-mails and SMS."""
from datetime import timedelta

from app.extensions import db
from app.models import EmailMessage, MailConfig, utcnow
from app.services import delivery, mailer, scheduler

from .test_tenancy import csrf, login


def test_settings_page_saves_and_clamps(client):
    login(client, "admin@test.local", "password1234")
    page = client.get("/settings/email")
    assert b"Delivery &amp; retries" in page.data
    r = client.post("/settings/email", data={"_csrf": csrf(client, "/settings/email"), "action": "retries",
                                             "quick_retries": "3", "quick_delay": "2", "retry_every_minutes": "0.1",
                                             "max_attempts": "4", "retry_minutes": "60", "sms_retry_minutes": "30"},
                    follow_redirects=True)
    assert b"Retry settings saved" in r.data
    cfg = delivery.config()
    assert cfg["quick_retries"] == 3 and cfg["retry_every"] == 20  # clamped to the 20 s minimum
    assert delivery.quick_waits(cfg) == [2, 4, 8]
    # defaults: every 2 minutes, all retries within 20 minutes
    assert delivery.DEFAULTS["retry_every"] == 120 and delivery.DEFAULTS["retry_minutes"] == 20
    assert "every 2 min, up to 10 attempts within 20 min (SMS: 20 min)" in delivery.describe(delivery.DEFAULTS)
    client.post("/settings/email", data={"_csrf": csrf(client, "/settings/email"), "action": "retries",
                                         "quick_retries": "2", "quick_delay": "3", "retry_every_minutes": "5",
                                         "max_attempts": "10", "retry_minutes": "120", "sms_retry_minutes": "20"})
    assert delivery.config()["retry_every"] == 300 and delivery.config()["retry_minutes"] == 120


def test_immediate_retries_follow_settings(app, monkeypatch):
    db.session.add(MailConfig(client_id=None, host="smtp.test", port=587, security="starttls",
                              from_email="no-reply@catics.tg", enabled=True))
    delivery.save({"quick_retries": 2, "quick_delay": 1, "retry_every": 60, "max_attempts": 3, "retry_minutes": 20})
    db.session.commit()
    calls, sleeps = [], []

    def flaky(cfg, mime, reuse=True):
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("network blip")

    monkeypatch.setattr(mailer, "_smtp_send", flaky)
    monkeypatch.setattr(mailer.time, "sleep", lambda s: sleeps.append(s))
    app.config["TESTING"] = False  # quick retries are skipped in tests unless asked for
    try:
        m = mailer.send(to_email="a@x.tg", to_name=None, subject="S", template="notice", kind="t",
                        heading="H", paragraphs=["p"])
    finally:
        app.config["TESTING"] = True
    db.session.refresh(m)
    assert m.status == "sent" and len(calls) == 3 and sleeps == [1, 2] and m.attempts == 1


def test_worker_retries_until_the_limit(app, monkeypatch):
    db.session.add(MailConfig(client_id=None, host="smtp.test", port=587, security="starttls",
                              from_email="no-reply@catics.tg", enabled=True))
    delivery.save({"quick_retries": 0, "quick_delay": 1, "retry_every": 20, "max_attempts": 2, "retry_minutes": 20})
    from app.models import Setting

    # a message older than the 20-minute window is no longer retried
    old = EmailMessage(to_email="o@x.tg", subject="s", body_text="b", body_html="b", kind="t", status="failed",
                       created_at=utcnow() - timedelta(minutes=25))
    db.session.add(old)
    db.session.commit()
    assert old.id not in [m.id for m in db.session.query(EmailMessage).filter(*delivery.due_filter(EmailMessage))]
    db.session.commit()
    monkeypatch.setattr(mailer, "_smtp_send", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down")))
    m = mailer.send(to_email="b@x.tg", to_name=None, subject="S", template="notice", kind="t",
                    heading="H", paragraphs=["p"])
    db.session.refresh(m)
    assert m.status == "failed" and m.attempts == 1
    # too early: the worker waits retry_every seconds
    m.created_at = utcnow() - timedelta(minutes=5)
    db.session.commit()
    assert db.session.query(EmailMessage).filter(*delivery.due_filter(EmailMessage)).count() == 0
    m.last_attempt_at = utcnow() - timedelta(seconds=30)
    db.session.commit()
    scheduler.tick()
    db.session.refresh(m)
    assert m.attempts == 2
    m.last_attempt_at = utcnow() - timedelta(minutes=5)
    db.session.commit()
    assert db.session.query(EmailMessage).filter(*delivery.due_filter(EmailMessage)).count() == 0  # limit reached

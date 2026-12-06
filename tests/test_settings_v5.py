"""Settings hub: e-mail server (platform and organisation), notifications, API & webhooks, navigation."""
import json

from app.extensions import db
from app.models import EmailMessage, MailConfig, WebhookDelivery, WebhookEndpoint
from app.services import agreements, mailer, webhooks

from .conftest import make_pdf
from .test_features_v3 import FakeResp, _org_admin, _tok
from .test_tenancy import csrf, login


class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        if password == "wrong":
            raise OSError("535 authentication failed")

    def send_message(self, msg):
        FakeSMTP.sent.append((self.host, msg))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_platform_mail_server_and_test_send(app, monkeypatch):
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent = []
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    assert su.get("/settings").headers["Location"].endswith("/platform/settings")
    page = su.get("/settings/email")
    assert b"No mail server configured" in page.data
    form = {"_csrf": _tok(su, "/settings/email"), "host": "smtp.example.com", "port": "587", "security": "starttls",
            "username": "mailer", "password": "wrong", "from_email": "no-reply@example.com", "from_name": "CATICS",
            "enabled": "on"}
    r = su.post("/settings/email", data={**form, "action": "test", "test_to": "me@example.com"}, follow_redirects=True)
    assert b"The test failed" in r.data
    su.post("/settings/email", data={**form, "password": "s3cret", "action": "server"})
    cfg = db.session.query(MailConfig).filter(MailConfig.client_id.is_(None)).one()
    assert cfg.password == "s3cret" and cfg.host == "smtp.example.com"
    r = su.post("/settings/email", data={**form, "password": "", "action": "test", "test_to": "me@example.com"},
                follow_redirects=True)
    assert b"Test e-mail sent" in r.data and FakeSMTP.sent[-1][1]["To"] == "me@example.com"
    assert db.session.get(MailConfig, cfg.id).password == "s3cret"  # empty field keeps the saved password
    assert mailer.server_for(None)["source"] == "platform"


def test_org_mail_server_notifications_and_attachment(app, api_client, monkeypatch):
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent = []
    c, user, org = _org_admin(app, api_client)
    c.post("/settings/email", data={"_csrf": _tok(c, "/settings/email"), "action": "server", "use_own": "on",
                                    "host": "smtp.acme.test", "port": "587", "security": "starttls",
                                    "from_email": "sign@acme.test", "from_name": "Acme"})
    assert mailer.server_for(org.id)["source"] == "organisation"
    c.post("/settings/email", data={"_csrf": _tok(c, "/settings/email"), "action": "sender", "sender_on_view": "on",
                                    "sender_on_sign": "on", "completed_copy": "on", "attach_pdf": "on"})
    db.session.refresh(org)
    assert org.notifications == {"sender_on_view": True, "sender_on_sign": True, "completed_copy": True,
                                 "attach_pdf": True}
    doc = agreements.create(org, pdf=make_pdf(1), title="Lease", sender=user,
                            recipients=[{"name": "Awa", "email": "awa@example.com"},
                                        {"name": "Yao", "email": "yao@example.com", "order": 2}])
    assert FakeSMTP.sent and FakeSMTP.sent[-1][0] == "smtp.acme.test"
    awa = doc.recipients[0]
    agreements.mark_viewed(awa, None, None)
    agreements.sign(awa, kind="typed", value="Awa", ip=None, ua=None, consent=True)
    kinds = [m.subject for m in db.session.query(EmailMessage).filter_by(document_id=doc.id).all()]
    assert "Viewed: Lease" in kinds and "Signed: Lease" in kinds
    yao = doc.recipients[1]
    agreements.sign(yao, kind="typed", value="Yao", ip=None, ua=None, consent=True)
    done = [m for _, m in FakeSMTP.sent if m["Subject"] == "Completed: Lease"]
    assert done and any(p.get_filename() and p.get_filename().endswith("(signed).pdf") for p in done[0].iter_attachments())
    # Switching the own server off falls back to the platform / outbox.
    c.post("/settings/email", data={"_csrf": _tok(c, "/settings/email"), "action": "server"})
    assert mailer.server_for(org.id) is None


def test_api_settings_keys_and_webhooks(app, api_client, monkeypatch):
    calls = []

    def fake_post(url, data=None, headers=None, timeout=None):
        calls.append((url, json.loads(data), headers))
        return FakeResp(500 if "broken" in url else 200, {})

    monkeypatch.setattr(webhooks.requests, "post", fake_post)
    c, user, org = _org_admin(app, api_client)
    page = c.get("/settings/api")
    assert b"Quick start" in page.data and org.client_key.encode() in page.data
    r = c.post("/settings/api", data={"_csrf": _tok(c, "/settings/api"), "action": "key", "name": "ERP"})
    assert b"csk_" in r.data
    c.post("/settings/api", data={"_csrf": _tok(c, "/settings/api"), "action": "endpoint", "url": "ftp://x"})
    assert db.session.query(WebhookEndpoint).count() == 0
    c.post("/settings/api", data={"_csrf": _tok(c, "/settings/api"), "action": "endpoint",
                                  "url": "https://erp.example/hook", "events": ["recipient.signed", "document.signed"]})
    c.post("/settings/api", data={"_csrf": _tok(c, "/settings/api"), "action": "endpoint",
                                  "url": "https://broken.example/hook"})
    ok_ep, bad_ep = db.session.query(WebhookEndpoint).order_by(WebhookEndpoint.id).all()
    assert ok_ep.events == ["recipient.signed", "document.signed"] and bad_ep.events == []
    r = c.post(f"/settings/api/webhooks/{ok_ep.id}/test", data={"_csrf": _tok(c, "/settings/api")}, follow_redirects=True)
    assert b"Test event delivered" in r.data
    assert calls[-1][2]["X-Catics-Signature"].startswith("sha256=")

    doc = agreements.create(org, pdf=make_pdf(1), title="NDA", recipients=[{"name": "Awa", "email": "awa@example.com"}])
    agreements.sign(doc.recipients[0], kind="typed", value="Awa", ip=None, ua=None, consent=True)
    events_ok = [b["event"] for u, b, _ in calls if u == ok_ep.url]
    events_bad = [b["event"] for u, b, _ in calls if u == bad_ep.url]
    assert "recipient.signed" in events_ok and "document.signed" in events_ok and "agreement.sent" not in events_ok
    assert "agreement.sent" in events_bad
    db.session.refresh(bad_ep)
    assert bad_ep.failures >= 2 and bad_ep.last_status == 500
    log = c.get("/settings/api")
    assert b"recipient.signed" in log.data
    assert db.session.query(WebhookDelivery).filter_by(ok=False).count() >= 2
    c.post(f"/settings/api/webhooks/{bad_ep.id}/delete", data={"_csrf": _tok(c, "/settings/api")})
    assert db.session.query(WebhookEndpoint).count() == 1


def test_navigation_is_short_and_settings_hub(app, api_client):
    c, user, org = _org_admin(app, api_client)
    home = c.get("/home").data
    assert b'class="new-menu"' in home and b"<span>Settings</span></a>" in home
    for label in (b"Deposit targets</a>", b"E-mail outbox</a>", b"Audit log</a>"):
        assert label not in home  # moved into Settings
    assert c.get("/settings").headers["Location"].endswith("/settings/organisation")
    for path in ("/settings/organisation", "/settings/email", "/settings/api", "/settings/branding", "/users",
                 "/deposit-targets", "/audit", "/outbox", "/alerts", "/certificate", "/integrations", "/account"):
        page = c.get(path)
        assert page.status_code == 200, path
        assert b"settings-nav" in page.data, path

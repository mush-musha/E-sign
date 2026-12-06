"""SMS & WhatsApp: provider settings, invitations, SMS identity codes, completion notices."""
import json

from app.extensions import db
from app.models import Recipient, SmsConfig, SmsMessage
from app.services import agreements, sms

from .conftest import make_pdf
from .test_features_v3 import FakeResp, _org_admin, _tok
from .test_tenancy import login


def _configure(app, provider="twilio", **extra):
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    data = {"_csrf": _tok(su, "/settings/sms"), "provider": provider, "enabled": "on", "account": "AC123",
            "secret": "tok", "sender": "+15005550006", "whatsapp_from": "+14155238886", "default_country": "+228",
            "action": "save", **extra}
    su.post("/settings/sms", data=data)
    return su


def test_normalize_numbers():
    assert sms.normalize("90 12 34 56") == "+22890123456"
    assert sms.normalize("0022890123456") == "+22890123456"
    assert sms.normalize("+228 90-12-34-56") == "+22890123456"
    assert sms.normalize("12") is None


def test_sms_settings_and_test_message(app, monkeypatch):
    calls = []
    monkeypatch.setattr(sms.requests, "post", lambda url, **kw: calls.append((url, kw)) or FakeResp(201, {"sid": "SM1"}))
    su = _configure(app)
    cfg = db.session.query(SmsConfig).one()
    assert cfg.secret == "tok" and cfg.provider == "twilio"
    r = su.post("/settings/sms", data={"_csrf": _tok(su, "/settings/sms"), "provider": "twilio", "enabled": "on",
                                       "account": "AC123", "sender": "+15005550006", "whatsapp_from": "+14155238886",
                                       "default_country": "+228", "action": "test", "test_to": "90123456",
                                       "test_channel": "whatsapp"}, follow_redirects=True)
    assert b"Test message sent" in r.data
    assert calls[-1][1]["data"]["To"] == "whatsapp:+22890123456"
    assert calls[-1][1]["data"]["From"] == "whatsapp:+14155238886"
    assert db.session.query(SmsConfig).one().secret == "tok"  # kept when left empty


def test_invitation_and_sms_code(app, api_client, monkeypatch):
    calls = []
    monkeypatch.setattr(sms.requests, "post", lambda url, **kw: calls.append((url, kw)) or FakeResp(201, {"sid": "SM1"}))
    _configure(app)
    c, user, org = _org_admin(app, api_client)
    from .test_zoho import _wizard_upload

    doc, _ = _wizard_upload(c, make_pdf(1), title="Prêt")
    r = c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "r_id": [""], "r_name": ["Kofi"],
        "r_email": ["kofi@example.com"], "r_role": ["signer"], "r_auth": ["sms_otp"], "r_code": [""],
        "r_lang": ["fr"], "r_phone": [""], "r_notify": ["sms"], "go": "next"}, follow_redirects=True)
    assert "mobile" in r.get_data(as_text=True).lower()  # number required
    c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "r_id": [""], "r_name": ["Kofi"],
        "r_email": ["kofi@example.com"], "r_role": ["signer"], "r_auth": ["sms_otp"], "r_code": [""],
        "r_lang": ["fr"], "r_phone": ["90 12 34 56"], "r_notify": ["sms"], "go": "next"})
    db.session.refresh(doc)
    rec = doc.recipients[0]
    assert rec.phone == "+22890123456" and rec.notify_channel == "sms" and rec.language == "fr"
    c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review"),
                                                            "when": "now"})
    invite = db.session.query(SmsMessage).filter_by(kind="sign_request").one()
    assert invite.status == "sent" and "vous demande de signer « Prêt »" in invite.body and f"/s/{rec.token}" in invite.body
    # Identity check by SMS code
    pub = app.test_client()
    page = pub.get(f"/s/{rec.token}").get_data(as_text=True)
    assert "SMS" in page
    pub.post(f"/s/{rec.token}/auth", data={"_csrf": _tok(pub, f"/s/{rec.token}"), "action": "send"})
    otp = db.session.query(SmsMessage).filter_by(kind="otp").one()
    code = [w for w in otp.body.replace(".", " ").split() if w.isdigit() and len(w) == 6][0]
    assert not db.session.query(SmsMessage).filter_by(kind="otp", channel="whatsapp").count()
    pub.post(f"/s/{rec.token}/auth", data={"_csrf": _tok(pub, f"/s/{rec.token}"), "code": code})
    db.session.refresh(rec)
    agreements.sign(db.session.get(Recipient, rec.id), kind="typed", value="Kofi", ip=None, ua=None, consent=True)
    assert db.session.query(SmsMessage).filter_by(kind="completed").count() == 1


def test_api_phone_and_test_mode(app, api_client):
    _configure(app, provider="log")
    cid, h = api_client
    import base64

    r = app.test_client().post("/api/v1/agreements", headers=h, json={
        "title": "NDA", "document": base64.b64encode(make_pdf(1)).decode(),
        "recipients": [{"name": "Esi", "email": "esi@example.com", "phone": "+228 91 00 00 00", "notifyBy": "whatsapp"}]})
    assert r.status_code == 201, r.json
    msg = db.session.query(SmsMessage).one()
    assert msg.status == "logged" and msg.channel == "whatsapp" and msg.to_phone == "+22891000000"
    bad = app.test_client().post("/api/v1/agreements", headers=h, json={
        "title": "NDA", "document": base64.b64encode(make_pdf(1)).decode(),
        "recipients": [{"name": "Esi", "email": "esi@example.com", "notifyBy": "sms"}]})
    assert bad.status_code == 422

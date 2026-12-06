"""Identity codes cannot be brute-forced: resend limits and lock-out."""
import re
from datetime import timedelta

from app.extensions import db
from app.models import EmailMessage, utcnow
from app.services import agreements

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def _doc(org, sender=None, **r):
    return agreements.create(org, pdf=make_pdf(1), title="Loan", sender=sender, recipients=[
        {"name": "Ama Doe", "email": "ama@x.tg", "authMethod": "email_otp", **r}])


def test_resend_is_rate_limited(app, api_client):
    _, _, org = _org_admin(app, api_client)
    r = _doc(org).recipients[0]
    pub = app.test_client()
    url = f"/s/{r.token}"
    pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "action": "send"})
    res = pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "action": "send"}, follow_redirects=True)
    assert b"Please wait" in res.data
    assert db.session.query(EmailMessage).filter_by(kind="otp", to_email="ama@x.tg").count() == 1
    # after a minute: allowed again, up to 5 an hour
    for i in range(6):
        db.session.refresh(r)
        r.auth_guard = {**r.auth_guard, "sends": [(utcnow() - timedelta(minutes=2 + j)).isoformat()
                                                 for j in range(len(r.auth_guard["sends"]))]}
        db.session.commit()
        pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "action": "send"})
    assert db.session.query(EmailMessage).filter_by(kind="otp", to_email="ama@x.tg").count() == 5


def test_lock_after_ten_wrong_codes_and_sender_told(app, api_client):
    _, boss, org = _org_admin(app, api_client)
    r = _doc(org, sender=boss, authMethod="access_code", accessCode="4821").recipients[0]
    pub = app.test_client()
    url = f"/s/{r.token}"
    for _ in range(10):
        pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "code": "0000"})
    res = pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "code": "4821"}, follow_redirects=True)
    assert b"Too many wrong codes" in res.data  # even the right code is refused while locked
    assert db.session.query(EmailMessage).filter(EmailMessage.to_email == boss.email,
                                                 EmailMessage.subject.like("Signing locked%")).count() == 1
    db.session.refresh(r)
    r.auth_guard = {**r.auth_guard, "locked_until": (utcnow() - timedelta(seconds=1)).isoformat()}
    db.session.commit()
    pub.post(f"{url}/auth", data={"_csrf": _tok(pub, url), "code": "4821"})
    assert b"Too many wrong codes" not in pub.get(url).data


def test_api_otp_is_delivered_and_guarded(client, api_client, app):
    from .conftest import sign_payload

    _, h = api_client
    body = sign_payload(ref="OTP-1")
    body["consent"] = {"mode": "otp"}
    body["signatory"]["email"] = "kofi@x.tg"
    r = client.post("/api/v1/documents/sign", json=body, headers={**h, "Idempotency-Key": "otp-g"})
    assert r.status_code in (200, 201, 202), r.json
    pid = r.json["data"]["documentId"]
    m = db.session.query(EmailMessage).filter_by(kind="otp", to_email="kofi@x.tg").one()
    assert re.search(r"\b\d{6}\b", m.body_text)
    again = client.post(f"/api/v1/documents/{pid}/otp", headers=h)
    assert again.status_code == 429 and again.json["error"]["code"] == "RATE_LIMITED"

"""Personal data: the public "Your data" page, export, erasure requests, retention."""
import io
import json
import re
import zipfile
from datetime import timedelta

from app import storage
from app.extensions import db
from app.models import Contact, DataRequest, Document, EmailMessage, Recipient, User, _aware, utcnow
from app.services import agreements, privacy

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def _signed_agreement(app, org, email="awa@example.com", title="Lease"):
    doc = agreements.create(org, pdf=make_pdf(1), title=title,
                            recipients=[{"name": "Awa Koné", "email": email}], save_contacts=True)
    r = doc.recipients[0]
    pub = app.test_client()
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": "Awa Koné", "consent": "on"})
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited"), doc.status
    return doc


def _portal_login(app, email):
    c = app.test_client()
    c.post("/privacy", data={"_csrf": _tok(c, "/privacy"), "action": "send", "email": email})
    msg = db.session.query(EmailMessage).filter_by(to_email=email, kind="privacy_code").order_by(EmailMessage.id.desc()).first()
    code = re.search(r"\b(\d{6})\b", msg.body_text).group(1)
    r = c.post("/privacy", data={"_csrf": _tok(c, "/privacy"), "action": "verify", "code": code})
    assert r.headers["Location"].endswith("/privacy/me")
    return c


def test_portal_export_and_erasure_request(app, api_client):
    admin, _, org = _org_admin(app, api_client)
    doc = _signed_agreement(app, org)
    other = agreements.create(org, pdf=make_pdf(1), title="Pending NDA",
                              recipients=[{"name": "Awa Koné", "email": "AWA@example.com"}])

    # wrong code is refused; unknown addresses get the same answer (no account discovery)
    c = app.test_client()
    c.post("/privacy", data={"_csrf": _tok(c, "/privacy"), "action": "send", "email": "nobody@example.com"})
    r = c.post("/privacy", data={"_csrf": _tok(c, "/privacy"), "action": "verify", "code": "000000"},
               follow_redirects=True)
    assert b"not correct" in r.data
    assert c.get("/privacy/me").status_code == 302

    c = _portal_login(app, "awa@example.com")
    page = c.get("/privacy/me")
    assert org.name.encode() in page.data and b"1 in progress" in page.data

    z = zipfile.ZipFile(io.BytesIO(c.get("/privacy/me/export.zip").data))
    data = json.loads(z.read("your-data.json"))
    titles = {d["document"] for d in data["documents"]}
    assert titles == {"Lease", "Pending NDA"}
    assert any(n.startswith("documents/Lease") for n in z.namelist())  # signed copy included
    assert data["contacts"] and data["messages"]

    r = c.post("/privacy/me/erase", data={"_csrf": _tok(c, "/privacy/me"), "org": str(org.id),
                                          "reason": "No longer a customer", "confirm": "on"})
    req = db.session.query(DataRequest).filter_by(client_id=org.id).one()
    assert req.status == "open" and _aware(req.due_at) > utcnow() + timedelta(days=29)
    # the org admin is told and the person gets a receipt
    assert db.session.query(EmailMessage).filter_by(to_email="boss@acme.test", kind="privacy").count() == 1
    assert db.session.query(EmailMessage).filter_by(to_email="awa@example.com", kind="privacy").count() == 1

    # admin queue → erase now, keeping the signed contract
    q = admin.get("/settings/data-requests")
    assert b"awa@example.com" in q.data
    detail = admin.get(f"/settings/data-requests/{req.public_id}")
    assert b"will be recalled" in detail.data
    admin.post(f"/settings/data-requests/{req.public_id}/erase",
               data={"_csrf": _tok(admin, f"/settings/data-requests/{req.public_id}")})
    db.session.refresh(req)
    assert req.status == "completed" and "erased.invalid" in req.email
    assert req.result["recipients"] == 2 and req.result["agreementsRecalled"] == 1
    assert db.session.query(Recipient).filter(Recipient.email.ilike("awa@example.com")).count() == 0
    assert db.session.query(Contact).filter_by(email="awa@example.com").count() == 0
    db.session.refresh(doc)
    db.session.refresh(other)
    assert other.status == "cancelled"
    assert doc.signed_key and storage.load(doc.signed_key)  # signed PDF kept (legal record)
    assert doc.recipients[0].name == privacy.ERASED_NAME and doc.recipients[0].ip is None
    done = db.session.query(EmailMessage).filter_by(to_email="awa@example.com", kind="privacy") \
        .order_by(EmailMessage.id.desc()).first()
    assert "erased" in done.subject


def test_hold_reject_and_automatic_erasure(app, api_client):
    admin, _, org = _org_admin(app, api_client)
    doc = _signed_agreement(app, org, email="kofi@example.com")
    [req] = privacy.create_requests("kofi@example.com", client_ids=[org.id], reason=None)
    url = f"/settings/data-requests/{req.public_id}"
    r = admin.post(f"{url}/hold", data={"_csrf": _tok(admin, url), "note": ""}, follow_redirects=True)
    assert b"Give a reason" in r.data
    admin.post(f"{url}/hold", data={"_csrf": _tok(admin, url), "note": "Loan contract kept 10 years"})
    db.session.refresh(req)
    assert req.status == "on_hold"
    req.due_at = utcnow() - timedelta(days=1)
    db.session.commit()
    assert privacy.run_due() == 0  # on hold: nothing happens

    admin.post(f"{url}/reopen", data={"_csrf": _tok(admin, url)})
    db.session.refresh(req)
    req.due_at = utcnow() - timedelta(minutes=1)
    req.delete_documents = True
    db.session.commit()
    assert privacy.run_due() == 1
    db.session.refresh(doc)
    assert doc.purged_at is not None and doc.signed_key is None


def test_retention_deletes_old_documents(app, api_client):
    admin, _, org = _org_admin(app, api_client)
    doc = _signed_agreement(app, org, email="esi@example.com")
    admin.post("/settings/data-requests", data={"_csrf": _tok(admin, "/settings/data-requests"),
                                                "retention": "365", "privacy_contact": "dpo@acme.test"})
    db.session.refresh(org)
    assert org.retention_days == 365 and org.privacy_contact == "dpo@acme.test"
    assert privacy.apply_retention() == 0
    doc.completed_at = utcnow() - timedelta(days=400)
    db.session.commit()
    assert privacy.apply_retention() == 1
    db.session.refresh(doc)
    assert doc.purged_at and doc.original_key is None


def test_account_export_and_deletion_request(app, api_client):
    c, user, org = _org_admin(app, api_client, role="sender", email="sender@acme.test")
    admin, _, _ = _org_admin(app, api_client, email="boss2@acme.test")
    z = zipfile.ZipFile(io.BytesIO(c.get("/account/data.zip").data))
    data = json.loads(z.read("your-data.json"))
    assert data["account"]["email"] == "sender@acme.test" and data["activity"]
    r = c.post("/account/delete", data={"_csrf": _tok(c, "/account"), "password": "wrong"}, follow_redirects=True)
    assert b"not correct" in r.data
    c.post("/account/delete", data={"_csrf": _tok(c, "/account"), "password": "password1234"})
    req = db.session.query(DataRequest).filter_by(subject_type="user").one()
    url = f"/settings/data-requests/{req.public_id}"
    admin.post(f"{url}/erase", data={"_csrf": _tok(admin, url)})
    u = db.session.get(User, user.id)
    assert not u.active and u.email.endswith("@erased.invalid")


def test_only_super_admin_cannot_delete_account(client):
    from .test_tenancy import csrf, login

    login(client, "admin@test.local", "password1234")
    r = client.post("/account/delete", data={"_csrf": csrf(client, "/account"), "password": "password1234"},
                    follow_redirects=True)
    assert b"only super admin" in r.data


def test_account_deletion_raises_an_alert(app, api_client):
    from app.models import Alert

    c, user, org = _org_admin(app, api_client, role="sender", email="leaver@acme.test")
    admin, _, _ = _org_admin(app, api_client, email="boss3@acme.test")
    c.post("/account/delete", data={"_csrf": _tok(c, "/account"), "password": "password1234", "reason": "Leaving"})
    req = db.session.query(DataRequest).filter_by(subject_type="user").one()
    a = db.session.query(Alert).filter_by(kind="account_deletion").one()
    assert "leaver@acme.test" in a.message and a.client_id == org.id and not a.acknowledged
    # super admin (platform alert recipient) and the org admin are e-mailed, with a link to the request
    for to in ("admin@test.local", "boss3@acme.test"):
        m = db.session.query(EmailMessage).filter_by(kind="alert", to_email=to).one()
        assert f"/settings/data-requests/{req.public_id}" in m.body_text
    su = app.test_client()
    from .test_tenancy import login

    login(su, "admin@test.local", "password1234")
    assert b"Review the request" in su.get("/alerts").data
    url = f"/settings/data-requests/{req.public_id}"
    admin.post(f"{url}/hold", data={"_csrf": _tok(admin, url), "note": "Pending handover"})
    db.session.refresh(a)
    assert a.acknowledged

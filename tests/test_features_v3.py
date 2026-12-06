"""Version 3: two-step verification, API keys, contacts, scheduled sending, sign links,
branding / signer options, registration documents and Google Drive (Google API mocked)."""
import io
import re
from datetime import timedelta

import pytest
from PIL import Image

from app.extensions import db
from app.models import (
    ApiKey,
    Client,
    Contact,
    Document,
    DriveConnection,
    EmailMessage,
    OrgDocument,
    Setting,
    SignLink,
    User,
    utcnow,
)
from app.services import agreements, gdrive, twofa

from .conftest import b64, make_pdf
from .test_tenancy import csrf, login


def _org_admin(app, api_client, email="boss@acme.test", role="org_admin"):
    cid, _ = api_client
    u = User(email=email, name="Ama Mensah", role=role, client_id=cid)
    u.set_password("password1234")
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    assert login(c, email, "password1234").status_code == 302
    return c, u, db.session.get(Client, cid)


def _tok(client, path):
    return csrf(client, path)


def _png(w=300, h=100) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (20, 60, 200)).save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- 2FA
def test_two_factor_setup_login_and_recovery(app, api_client):
    c, user, _ = _org_admin(app, api_client)
    c.post("/account", data={"_csrf": _tok(c, "/account"), "action": "2fa_start"})
    with c.session_transaction() as s:
        secret = s["2fa_pending"]
    assert c.get("/account/2fa.svg").mimetype == "image/svg+xml"
    r = c.post("/account", data={"_csrf": _tok(c, "/account"), "action": "2fa_confirm", "code": "000000"})
    assert db.session.get(User, user.id).totp_enabled is False
    r = c.post("/account", data={"_csrf": _tok(c, "/account"), "action": "2fa_confirm", "code": twofa.now_code(secret)})
    codes = re.findall(rb"<code>([0-9a-f]{6}-[0-9a-f]{6})</code>", r.data)
    assert len(codes) == 8
    db.session.expire_all()
    assert db.session.get(User, user.id).totp_enabled

    fresh = app.test_client()
    r = login(fresh, "boss@acme.test", "password1234")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login/verify")
    assert fresh.get("/documents").status_code == 302  # not signed in yet
    r = fresh.post("/login/verify", data={"_csrf": _tok(fresh, "/login/verify"), "code": "123456"})
    assert b"not correct" in r.data
    r = fresh.post("/login/verify", data={"_csrf": _tok(fresh, "/login/verify"), "code": twofa.now_code(secret)})
    assert r.status_code == 302 and fresh.get("/documents").status_code == 200

    # A recovery code works once.
    rc = codes[0].decode()
    for expected in (302, 200):
        f2 = app.test_client()
        login(f2, "boss@acme.test", "password1234")
        r = f2.post("/login/verify", data={"_csrf": _tok(f2, "/login/verify"), "code": rc})
        assert r.status_code == expected


def test_org_can_require_two_factor(app, api_client):
    c, user, org = _org_admin(app, api_client)
    c.post("/settings/organisation", data={"_csrf": _tok(c, "/settings/organisation"), "action": "security",
                                           "require_2fa": "on"})
    assert db.session.get(Client, org.id).require_2fa
    r = c.get("/documents")
    assert r.status_code == 302 and r.headers["Location"].endswith("/account")
    assert c.get("/account").status_code == 200


# --------------------------------------------------------------------------- API keys
def test_api_keys_create_use_revoke(app, api_client):
    c, _, org = _org_admin(app, api_client)
    r = c.post("/settings/api-keys", data={"_csrf": _tok(c, "/settings/organisation"), "name": "CRM"})
    key = re.search(rb"(csk_[A-Za-z0-9]+_[A-Za-z0-9_-]+)</code>", r.data).group(1).decode()
    api = app.test_client()
    assert api.get("/api/v1/agreements", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert api.get("/api/v1/agreements", headers={"Authorization": f"Bearer {key}x"}).status_code == 401
    k = db.session.query(ApiKey).filter_by(client_id=org.id).one()
    assert k.last_used_at is not None
    c.post(f"/settings/api-keys/{k.id}/revoke", data={"_csrf": _tok(c, "/settings/organisation")})
    assert api.get("/api/v1/agreements", headers={"Authorization": f"Bearer {key}"}).status_code == 401


# --------------------------------------------------------------------------- contacts
def test_contacts_crud_import_and_auto_save(app, api_client):
    c, _, org = _org_admin(app, api_client)
    c.post("/contacts", data={"_csrf": _tok(c, "/contacts"), "name": "Kofi Annan", "email": "kofi@example.com",
                              "company": "Acme"})
    csv_data = b"name,email,phone\nYao Mensah,yao@example.com,+228900\nbad row,not-an-email,\n"
    r = c.post("/contacts/import", data={"_csrf": _tok(c, "/contacts"), "csv": (io.BytesIO(csv_data), "c.csv")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"1 new" in r.data and b"1 skipped" in r.data
    assert db.session.query(Contact).filter_by(client_id=org.id).count() == 2
    page = c.get("/send/quick")
    assert b'list="contact-emails"' in page.data and b"kofi@example.com" in page.data
    agreements.create(org, pdf=make_pdf(1), title="NDA", recipients=[{"name": "New Person", "email": "new@example.com"}],
                      save_contacts=True)
    newc = db.session.query(Contact).filter_by(client_id=org.id, email="new@example.com").one()
    assert newc.documents_sent == 1
    assert b"new@example.com" in c.get("/contacts/export.csv").data


# --------------------------------------------------------------------------- scheduling
def test_scheduled_send_via_api_and_scheduler(app, api_client):
    cid, h = api_client
    when = (utcnow() + timedelta(hours=3)).isoformat()
    r = app.test_client().post("/api/v1/agreements", headers=h, json={
        "title": "Lease", "document": b64(make_pdf(1)), "sendAt": when,
        "recipients": [{"name": "Awa", "email": "awa@example.com"}]})
    assert r.status_code == 201, r.json
    assert r.json["data"]["status"] == "scheduled" and r.json["data"]["scheduledAt"]
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    assert db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").count() == 0
    assert agreements.send_due_scheduled() == 0
    doc.scheduled_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert agreements.send_due_scheduled() == 1
    db.session.refresh(doc)
    assert doc.status == "out_for_signature"
    assert db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").count() == 1
    bad = app.test_client().post("/api/v1/agreements", headers=h, json={
        "title": "X", "document": b64(make_pdf(1)), "sendAt": "2030-01-01T10:00:00",
        "recipients": [{"name": "Awa", "email": "awa@example.com"}]})
    assert bad.status_code == 422


def test_schedule_from_console_send_now_and_cancel(app, api_client):
    c, _, org = _org_admin(app, api_client, role="sender", email="sender@acme.test")
    later = (utcnow() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    r = c.post("/send/quick", data={"_csrf": _tok(c, "/send/quick"), "source": "upload", "title": "Offer letter",
                              "pdf": (io.BytesIO(make_pdf(1)), "o.pdf"), "r_name": "Esi", "r_email": "esi@example.com",
                              "r_role": "signer", "r_auth": "none", "r_code": "", "routing": "sequential",
                              "when": "later", "send_at": later, "tz_offset": "0", "expires_days": "10"},
               content_type="multipart/form-data")
    assert r.status_code == 302
    doc = db.session.query(Document).filter_by(title="Offer letter").one()
    assert doc.status == "scheduled"
    page = c.get(f"/documents/{doc.public_id}")
    assert b"Send now" in page.data
    c.post(f"/documents/{doc.public_id}/send-now", data={"_csrf": _tok(c, f"/documents/{doc.public_id}")})
    db.session.refresh(doc)
    assert doc.status == "out_for_signature"
    c.post(f"/documents/{doc.public_id}/cancel", data={"_csrf": _tok(c, f"/documents/{doc.public_id}"), "reason": "x"})
    db.session.refresh(doc)
    assert doc.status == "cancelled"


# --------------------------------------------------------------------------- sign links
def test_sign_link_public_flow_limit_and_qr(app, api_client):
    c, _, org = _org_admin(app, api_client)
    r = c.post("/links", data={"_csrf": _tok(c, "/links"), "name": "Volunteer waiver", "source": "upload",
                               "pdf": (io.BytesIO(make_pdf(2)), "w.pdf"), "title": "Waiver", "max_responses": "1",
                               "verify": "on", "countersigner_name": "HR", "countersigner_email": "hr@acme.test"},
               content_type="multipart/form-data")
    assert r.status_code == 302
    link = db.session.query(SignLink).one()
    assert c.get(f"/links/{link.id}/qr.svg").mimetype == "image/svg+xml"
    assert c.get(f"/links/{link.id}/qr.png").mimetype == "image/png"

    pub = app.test_client()
    page = pub.get(f"/l/{link.token}")
    assert page.status_code == 200 and b"Volunteer waiver" in page.data
    assert pub.get(f"/l/{link.token}/preview/1.png").mimetype == "image/png"
    r = pub.post(f"/l/{link.token}", data={"_csrf": _tok(pub, f"/l/{link.token}"), "name": "Kwame", "email": "nope"})
    assert b"valid e-mail" in r.data
    r = pub.post(f"/l/{link.token}", data={"_csrf": _tok(pub, f"/l/{link.token}"), "name": "Kwame Asante",
                                           "email": "kwame@example.com"})
    assert r.status_code == 302 and "/s/" in r.headers["Location"]
    doc = db.session.query(Document).filter_by(sign_link_id=link.id).one()
    assert doc.title == "Waiver – Kwame Asante"
    roles = [(x.email, x.order_index, x.auth_method) for x in doc.recipients]
    assert roles == [("kwame@example.com", 1, "email_otp"), ("hr@acme.test", 2, "none")]
    db.session.refresh(link)
    assert link.responses == 1 and link.state == "full"
    assert b"response limit" in app.test_client().get(f"/l/{link.token}").data
    # Pausing closes the form.
    c.post(f"/links/{link.id}/limits", data={"_csrf": _tok(c, f"/links/{link.id}"), "max_responses": ""})
    c.post(f"/links/{link.id}/pause", data={"_csrf": _tok(c, f"/links/{link.id}")})
    assert b"not available" in app.test_client().get(f"/l/{link.token}").data


# --------------------------------------------------------------------------- branding & signer options
def test_branding_logo_email_and_signer_options(app, api_client):
    c, _, org = _org_admin(app, api_client)
    r = c.post("/settings/branding", data={"_csrf": _tok(c, "/settings/branding"), "action": "brand",
                                           "brand_color": "#0d9488", "logo": (io.BytesIO(_png()), "logo.png")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    c.post("/settings/email", data={"_csrf": _tok(c, "/settings/email"), "action": "sender",
                                    "email_sender_name": "Acme Contracts", "reply_to": "contracts@acme.test",
                                    "email_footer": "Acme SA · Lomé", "sender_on_sign": "on", "completed_copy": "on"})
    org = db.session.get(Client, org.id)
    assert org.logo_key and org.brand_color == "#0d9488"
    assert app.test_client().get(f"/brand/{org.id}/logo.png").mimetype == "image/png"
    c.post("/settings/branding", data={"_csrf": _tok(c, "/settings/branding"), "action": "signer",
                                       "mode_typed": "on", "lock_name": "on"})
    org = db.session.get(Client, org.id)
    assert org.signer_options == {"modes": ["typed"], "allow_decline": False, "allow_delegate": False,
                                  "lock_name": True}

    doc = agreements.create(org, pdf=make_pdf(1), title="Contract",
                            recipients=[{"name": "Awa Koné", "email": "awa@example.com"}])
    mail = db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").one()
    assert mail.from_name == "Acme Contracts" and mail.reply_to == "contracts@acme.test"
    assert "Acme SA · Lomé" in mail.body_html and f"/brand/{org.id}/logo.png" in mail.body_html
    assert "Acme SA · Lomé" in mail.body_text

    r = doc.recipients[0]
    page = app.test_client().get(f"/s/{r.token}")
    assert b'value="drawn"' not in page.data and b"Decline to" not in page.data and b"readonly" in page.data
    with pytest.raises(Exception):
        agreements.decline(r, "no thanks", None)
    with pytest.raises(Exception):
        agreements.sign(r, kind="drawn", value="data:,", ip=None, ua=None, consent=True)
    agreements.sign(r, kind="typed", value="Someone Else", ip=None, ua=None, consent=True)
    db.session.refresh(r)
    assert r.signature_text == "Awa Koné"  # locked to the name the sender entered


# --------------------------------------------------------------------------- registration documents
def test_registration_documents_required_and_reviewed(app):
    Setting.put("registration_documents", "1")
    db.session.commit()
    c = app.test_client()
    base = {"org_name": "Lomé Assurances", "admin_name": "Owner", "email": "owner@la.tg", "password": "password1234",
            "password2": "password1234", "terms": "on"}
    r = c.post("/register", data={"_csrf": csrf(c, "/register"), **base}, content_type="multipart/form-data")
    assert b"registration certificate" in r.data
    assert db.session.query(Client).filter_by(name="Lomé Assurances").count() == 0
    r = c.post("/register", data={"_csrf": csrf(c, "/register"), **base,
                                  "doc_registration": (io.BytesIO(make_pdf(1)), "rccm.pdf", "application/pdf"),
                                  "doc_id": (io.BytesIO(_png()), "id.png", "image/png")},
               content_type="multipart/form-data")
    assert b"awaiting approval" in r.data
    org = db.session.query(Client).filter_by(name="Lomé Assurances").one()
    docs = db.session.query(OrgDocument).filter_by(client_id=org.id).all()
    assert sorted(d.kind for d in docs) == ["id", "registration"]
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    page = su.get(f"/organisations/{org.id}")
    assert b"rccm.pdf" in page.data
    reg = next(d for d in docs if d.kind == "registration")
    assert su.get(f"/org-documents/{reg.id}").data.startswith(b"%PDF")
    su.post(f"/org-documents/{reg.id}/accepted", data={"_csrf": _tok(su, f"/organisations/{org.id}")})
    assert db.session.get(OrgDocument, reg.id).status == "accepted"


# --------------------------------------------------------------------------- Google Drive (mocked)
class FakeResp:
    def __init__(self, status=200, data=None, content=b""):
        self.status_code, self._data, self.content = status, data or {}, content
        self.text = str(data)

    def json(self):
        return self._data


@pytest.fixture()
def drive(app, monkeypatch):
    app.config.update(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="secret")
    calls = []
    pdf = make_pdf(1, "From Drive")

    def fake_post(url, data=None, timeout=None, **kw):
        calls.append(("POST", url))
        if url == gdrive.TOKEN_URL:
            # id_token payload {"email": "owner@gmail.com"}
            return FakeResp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                                  "id_token": "x.eyJlbWFpbCI6ICJvd25lckBnbWFpbC5jb20ifQ.y"})
        return FakeResp(200, {})

    def fake_request(method, url, headers=None, timeout=None, **kw):
        calls.append((method, url, kw.get("params")))
        assert headers["Authorization"] == "Bearer at"
        params = kw.get("params") or {}
        if method == "GET" and url.endswith("/files") and "folder" in params.get("q", ""):
            return FakeResp(200, {"files": [{"id": "fold1234567", "name": "Signed"}]})
        if method == "GET" and url.endswith("/files"):
            return FakeResp(200, {"files": [{"id": "file1234567", "name": "Contract.pdf", "size": "1200"}]})
        if method == "GET" and params.get("alt") == "media":
            return FakeResp(200, content=pdf)
        if method == "GET":
            return FakeResp(200, {"id": "file1234567", "name": "Contract.pdf", "mimeType": "application/pdf",
                                  "size": str(len(pdf))})
        if method == "POST" and "upload" in url:
            return FakeResp(200, {"id": "uploaded12345", "name": "x.pdf"})
        if method == "POST":
            return FakeResp(200, {"id": "newfolder123", "name": kw.get("json", {}).get("name")})
        return FakeResp(404, {})

    monkeypatch.setattr(gdrive.requests, "post", fake_post)
    monkeypatch.setattr(gdrive.requests, "request", fake_request)
    return calls


def test_google_drive_connect_pick_send_and_save(app, api_client, drive):
    c, user, org = _org_admin(app, api_client)
    page = c.get("/integrations")
    assert b"Connect Google Drive" in page.data
    r = c.post("/integrations/google-drive/connect", data={"_csrf": _tok(c, "/integrations")})
    assert r.status_code == 302 and r.headers["Location"].startswith(gdrive.AUTH_URL)
    state = re.search(r"state=([^&]+)", r.headers["Location"]).group(1)
    assert c.get("/integrations/google-drive/callback?code=abc&state=wrong").status_code == 302
    assert db.session.query(DriveConnection).count() == 0
    c.post("/integrations/google-drive/connect", data={"_csrf": _tok(c, "/integrations")})
    with c.session_transaction() as s:
        state = s["drive_oauth"]["state"]
    c.get(f"/integrations/google-drive/callback?code=abc&state={state}")
    conn = db.session.query(DriveConnection).one()
    assert conn.account_email == "owner@gmail.com" and conn.refresh_token == "rt"

    browse = c.get("/integrations?browse=1")
    assert b"Signed" in browse.data
    c.post("/integrations/google-drive/settings", data={"_csrf": _tok(c, "/integrations"), "folder": "fold1234567|Signed"})
    assert db.session.get(DriveConnection, conn.id).folder_name == "Signed"

    files = c.get("/integrations/google-drive/files.json?q=contract").json
    assert files["connected"] and files["files"][0]["name"] == "Contract.pdf"

    r = c.post("/send/quick", data={"_csrf": _tok(c, "/send/quick"), "source": "drive", "drive_file_id": "file1234567",
                              "title": "Drive contract", "r_name": "Awa", "r_email": "awa@example.com",
                              "r_role": "signer", "r_auth": "none", "r_code": "", "routing": "sequential",
                              "drive_option": "1", "save_to_drive": "on", "when": "now"},
               content_type="multipart/form-data")
    assert r.status_code == 302, r.data
    doc = db.session.query(Document).filter_by(title="Drive contract").one()
    rec = doc.recipients[0]
    agreements.sign(rec, kind="typed", value="Awa", ip=None, ua=None, consent=True)
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited", "deposit_failed") and doc.drive_file_id == "uploaded12345"
    assert db.session.get(DriveConnection, conn.id).files_saved == 1
    uploads = [x for x in drive if x[0] == "POST" and "upload" in x[1]]
    assert len(uploads) == 1

    c.post("/integrations/google-drive/disconnect", data={"_csrf": _tok(c, "/integrations")})
    assert db.session.query(DriveConnection).count() == 0


def test_drive_not_configured_is_explained(app, api_client):
    c, _, _ = _org_admin(app, api_client)
    page = c.get("/integrations")
    assert b"Not configured on this server" in page.data

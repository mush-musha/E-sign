"""Multi-tenancy, registration, BI data, agreements API and the web signing ceremony."""
import base64
import re

from app.extensions import db
from app.models import Client, Document, EmailMessage, Recipient, Setting, User

from .conftest import b64, make_pdf, sign_payload


def csrf(client, path="/login"):
    return re.search(rb'name="_csrf" value="([^"]+)"', client.get(path).data).group(1).decode()


def login(client, email, password):
    r = client.post("/login", data={"_csrf": csrf(client), "email": email, "password": password})
    return r


def register(client, name, email):
    return client.post("/register", data={"_csrf": csrf(client, "/register"), "org_name": name, "admin_name": "Owner",
                                          "email": email, "password": "password1234", "password2": "password1234",
                                          "terms": "on", "country": "Togo"})


def test_self_registration_needs_approval(app):
    c = app.test_client()
    r = register(c, "Kara Microfinance", "owner@kara.tg")
    assert r.status_code == 200 and b"awaiting approval" in r.data
    org = db.session.query(Client).filter_by(name="Kara Microfinance").one()
    assert org.status == "pending" and org.self_registered
    assert db.session.query(EmailMessage).filter_by(to_email="admin@test.local", kind="org_registered").count() == 1
    r = login(app.test_client(), "owner@kara.tg", "password1234")
    assert b"awaiting approval" in r.data  # blocked until approved

    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    page = su.get(f"/organisations/{org.id}")
    assert page.status_code == 200 and b"Approve" in page.data
    tok = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
    su.post(f"/organisations/{org.id}/approve", data={"_csrf": tok})
    assert db.session.get(Client, org.id).status == "active"
    assert login(app.test_client(), "owner@kara.tg", "password1234").status_code == 302


def test_open_and_closed_registration(app):
    Setting.put("registration_mode", "open")
    db.session.commit()
    c = app.test_client()
    r = register(c, "Open Org", "o@open.org")
    assert r.status_code == 302 and db.session.query(Client).filter_by(name="Open Org").one().status == "active"
    Setting.put("registration_mode", "closed")
    db.session.commit()
    assert b"Registration is closed" in app.test_client().get("/register").data


def test_tenant_isolation_in_console(app, api_client):
    _, h = api_client
    doc_id = app.test_client().post("/api/v1/documents/sign", json=sign_payload(),
                                     headers={**h, "Idempotency-Key": "iso"}).json["data"]["documentId"]
    Setting.put("registration_mode", "open")
    db.session.commit()
    other = app.test_client()
    register(other, "Other Org", "boss@other.org")  # logged in as Other Org's admin
    assert other.get(f"/documents/{doc_id}").status_code == 404
    assert doc_id.encode() not in other.get("/documents").data
    data = other.get("/bi/data").get_json()
    assert data["kpis"]["received"] == 0 and "orgs" not in data
    assert other.get("/organisations").status_code == 403
    assert other.get("/platform/settings").status_code == 403

    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    d = su.get("/bi/data").get_json()
    assert d["kpis"]["received"] == 1 and len(d["orgs"]) == 1
    assert su.get(f"/documents/{doc_id}").status_code == 200


def test_suspended_org_api_blocked(app, api_client):
    cid, h = api_client
    org = db.session.get(Client, cid)
    org.status = "suspended"
    db.session.commit()
    r = app.test_client().post("/api/v1/documents/sign", json=sign_payload(), headers={**h, "Idempotency-Key": "s"})
    assert r.status_code == 403


def test_bi_data_shape(app, api_client):
    _, h = api_client
    c = app.test_client()
    for i, ch in enumerate(["web", "mobile", "mobile"]):
        c.post("/api/v1/documents/sign", json=sign_payload(ref=f"B{i}", sid=f"S{i}", channel=ch),
               headers={**h, "Idempotency-Key": f"bi{i}"})
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    d = su.get("/bi/data?granularity=week").get_json()
    assert d["kpis"]["signed"] == 3 and d["kpis"]["segmentRate"] == 100.0
    assert [f["stage"] for f in d["funnel"]] == ["Received", "Opened", "Signed", "Deposited"]
    mobile = next(x for x in d["channels"] if x["channel"] == "mobile")
    assert mobile["signed"] == 2 and mobile["segmentCustomers"] == 2
    assert sum(t["received"] for t in d["trend"]) == 3
    assert su.get("/bi/data?channel=web").get_json()["kpis"]["received"] == 1


def test_agreement_api_and_web_ceremony(app, api_client):
    _, h = api_client
    c = app.test_client()
    body = {"title": "Lease", "document": b64(make_pdf()), "routing": "sequential", "message": "Please sign",
            "recipients": [{"name": "Awa Koné", "email": "awa@example.com"},
                           {"name": "Yao M", "email": "yao@example.com", "authMethod": "access_code", "accessCode": "7788"}]}
    r = c.post("/api/v1/agreements", json=body, headers={**h, "Idempotency-Key": "lease-1"})
    assert r.status_code == 201, r.json
    data = r.json["data"]
    assert data["status"] == "out_for_signature" and data["recipients"][0]["waitingOn"] is True
    replay = c.post("/api/v1/agreements", json=body, headers={**h, "Idempotency-Key": "lease-1"})
    assert replay.status_code == 200 and replay.json["replayed"] is True

    awa = db.session.query(Recipient).filter_by(email="awa@example.com").one()
    web = app.test_client()
    page = web.get(f"/s/{awa.token}")
    assert page.status_code == 200 and b"Sign document" in page.data
    assert web.get(f"/s/{awa.token}/page/1.png").mimetype == "image/png"
    tok = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
    web.post(f"/s/{awa.token}/sign", data={"_csrf": tok, "kind": "typed", "typed_name": "Awa Koné", "consent": "on"})
    assert db.session.get(Recipient, awa.id).status == "signed"

    yao = db.session.query(Recipient).filter_by(email="yao@example.com").one()
    web2 = app.test_client()
    assert b"Access code" in web2.get(f"/s/{yao.token}").data
    tok = re.search(rb'name="_csrf" value="([^"]+)"', web2.get(f"/s/{yao.token}").data).group(1).decode()
    web2.post(f"/s/{yao.token}/auth", data={"_csrf": tok, "code": "7788"})
    page = web2.get(f"/s/{yao.token}")
    assert b"Sign document" in page.data
    tok = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
    web2.post(f"/s/{yao.token}/sign", data={"_csrf": tok, "kind": "typed", "typed_name": "Yao M", "consent": "on"})

    final = c.get(f"/api/v1/agreements/{data['documentId']}", headers=h).json["data"]
    assert final["status"] in ("signed", "deposited") and final["completedAt"]
    dl = web2.get(f"/s/{yao.token}/download")
    assert dl.status_code == 200 and dl.data[:5] == b"%PDF-"
    report = c.get(f"/api/v1/agreements/{data['documentId']}/audit-report", headers=h)
    assert report.status_code == 200 and report.mimetype == "application/pdf"


def test_console_send_and_bulk(app, api_client):
    cid, _ = api_client
    u = User(email="sender@acme.test", name="Sender", role="sender", client_id=cid)
    u.set_password("password1234")
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    login(c, "sender@acme.test", "password1234")
    import io

    tok = csrf(c, "/send/quick")
    r = c.post("/send/quick", data={"_csrf": tok, "source": "upload", "title": "Offer letter", "routing": "parallel",
                              "r_name": ["A", "B"], "r_email": ["a@x.io", "b@x.io"], "r_role": ["signer", "cc"],
                              "r_auth": ["none", "none"], "r_code": ["", ""], "expires_days": "10",
                              "pdf": (io.BytesIO(make_pdf()), "offer.pdf")}, content_type="multipart/form-data")
    assert r.status_code == 302, r.data[:500]
    doc = db.session.query(Document).filter_by(title="Offer letter").one()
    assert doc.workflow == "agreement" and len(doc.recipients) == 2

    csv_data = b"name,email,segment\nAwa,awa@x.io,OBA\nYao,yao@x.io,OBA\nBad,not-an-email,\n"
    tok = csrf(c, "/send/bulk")
    r = c.post("/send/bulk", data={"_csrf": tok, "source": "upload", "title": "Contract – {name}",
                                   "pdf": (io.BytesIO(make_pdf()), "c.pdf"), "csv": (io.BytesIO(csv_data), "r.csv")},
               content_type="multipart/form-data")
    assert r.status_code == 302 and "/send/bulk/" in r.headers["Location"]
    page = c.get(r.headers["Location"])
    assert b"2 ready to send" in page.data and b"not-an-email" in page.data
    pid = r.headers["Location"].rsplit("/", 1)[-1]
    c.post(f"/send/bulk/{pid}/mapping", data={"_csrf": csrf(c, f"/send/bulk/{pid}"), "map_signer.name": "name",
                                              "map_signer.email": "email", "go": "send"})
    assert db.session.query(Document).filter(Document.title == "Contract – Awa").count() == 1
    assert c.get("/organisations").status_code == 403  # senders are not super admins

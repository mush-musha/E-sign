"""End-to-end tests mapped to the URS acceptance criteria (section 11)."""
import base64
import io
import os

from pypdf import PdfReader, PdfWriter

from app import audit
from app.cli import build_demo_template_pdf, make_client
from app.extensions import db
from app.models import Alert, Certificate, DepositTarget, Document, Template
from app.security import sha256_hex
from app.services import pdf_tools
from app import storage

from .conftest import b64, make_pdf, sign_payload


def H(headers, key):
    return {**headers, "Idempotency-Key": key}


# ---------------------------------------------------------------- auth
def test_token_rejects_bad_credentials(client):
    r = client.post("/api/v1/auth/token", json={"client_id": "nope", "client_secret": "x"})
    assert r.status_code == 401 and r.json["error"]["code"] == "UNAUTHORIZED"
    assert client.get("/api/v1/certificate").status_code == 401


# ---------------------------------------------------------------- AC-01 sign + appearance
def test_sign_document_end_to_end(client, api_client, tmp_path):
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(), headers=H(h, "k1"))
    assert r.status_code == 201, r.json
    d = r.json["data"]
    assert d["status"] == "deposited"  # signed, then deposited inline in tests
    assert d["signedSha256"] and d["certificateSerial"]

    pdf = client.get(f"/api/v1/documents/{d['documentId']}", headers=h)
    assert pdf.status_code == 200 and pdf.mimetype == "application/pdf"
    assert sha256_hex(pdf.data) == d["signedSha256"]
    reader = PdfReader(io.BytesIO(pdf.data))
    assert "/CaticsSignatoryData" in reader.metadata  # sealed, encrypted signatory data
    assert b"Awa Kon" not in reader.metadata["/CaticsSignatoryData"].encode()

    v = client.post("/api/v1/verify", json={"document": b64(pdf.data)})
    assert v.json["data"]["valid"] is True
    assert v.json["data"]["knownDocument"]["documentId"] == d["documentId"]

    # deposited file exists with the configured naming pattern
    files = list((tmp_path / "deposit").glob("*.pdf"))
    assert len(files) == 1 and files[0].name.startswith("CTR-1_")
    assert sha256_hex(files[0].read_bytes()) == d["signedSha256"]

    ev = client.get(f"/api/v1/documents/{d['documentId']}/evidence", headers=h).json["data"]
    assert ev["signatures"][0]["originalSha256"] == d["originalSha256"]
    assert ev["deposits"][0]["status"] == "success"


def test_multipart_upload(client, api_client):
    _, h = api_client
    import json

    data = {"payload": json.dumps({k: v for k, v in sign_payload(ref="MP-1").items() if k != "document"}),
            "document": (io.BytesIO(make_pdf()), "c.pdf")}
    r = client.post("/api/v1/documents/sign", data=data, headers=H(h, "mp"), content_type="multipart/form-data")
    assert r.status_code == 201, r.json


# ---------------------------------------------------------------- AC-02 tamper
def test_tampered_document_is_detected(client, api_client):
    _, h = api_client
    d = client.post("/api/v1/documents/sign", json=sign_payload(), headers=H(h, "t1")).json["data"]
    pdf = bytearray(client.get(f"/api/v1/documents/{d['documentId']}", headers=h).data)
    i = pdf.find(b"Test contract")
    pdf[i] = ord("B")
    v = client.post("/api/v1/verify", json={"document": b64(bytes(pdf))}).json["data"]
    assert v["valid"] is False


# ---------------------------------------------------------------- validation
def test_invalid_and_unsafe_pdf(client, api_client):
    _, h = api_client
    bad = sign_payload(document=b64(b"hello"))
    r = client.post("/api/v1/documents/sign", json=bad, headers=H(h, "b1"))
    assert r.status_code == 422 and r.json["error"]["code"] == "INVALID_PDF"

    w = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf())))
    from pypdf.generic import DictionaryObject, NameObject, TextStringObject

    w._root_object[NameObject("/OpenAction")] = w._add_object(DictionaryObject({
        NameObject("/S"): NameObject("/JavaScript"), NameObject("/JS"): TextStringObject("app.alert('x');")}))
    buf = io.BytesIO()
    w.write(buf)
    r = client.post("/api/v1/documents/sign", json=sign_payload(document=b64(buf.getvalue())), headers=H(h, "b2"))
    assert r.status_code == 422 and r.json["error"]["code"] == "UNSAFE_PDF"

    r = client.post("/api/v1/documents/sign", json=sign_payload(channel="fax"), headers=H(h, "b3"))
    assert r.status_code == 422 and r.json["error"]["field"] == "channel"

    r = client.post("/api/v1/documents/sign", json=sign_payload(), headers=h)  # no idempotency key
    assert r.status_code == 422 and r.json["error"]["field"] == "Idempotency-Key"


# ---------------------------------------------------------------- AC-05 idempotency
def test_idempotency(client, api_client, app):
    _, h = api_client
    body = sign_payload(ref="IDEM")
    a = client.post("/api/v1/documents/sign", json=body, headers=H(h, "same"))
    b = client.post("/api/v1/documents/sign", json=body, headers=H(h, "same"))
    assert a.status_code == 201 and b.status_code == 200 and b.json["replayed"] is True
    assert a.json["data"]["documentId"] == b.json["data"]["documentId"]
    c = client.post("/api/v1/documents/sign", json=sign_payload(ref="OTHER"), headers=H(h, "same"))
    assert c.status_code == 409 and c.json["error"]["code"] == "DUPLICATE_REQUEST"
    cert = db.session.query(Certificate).filter_by(is_current=True).one()
    assert cert.volume_used == 1 and cert.documents_signed == 1


# ---------------------------------------------------------------- AC-03 template
def test_sign_from_template(client, api_client, app):
    _, h = api_client
    pdf = build_demo_template_pdf()
    tpl = Template(code="SUB", name="Subscription", fields=pdf_tools.template_fields(pdf),
                   storage_key=storage.save(pdf, "templates"), sha256=sha256_hex(pdf), page_count=2,
                   defaults={"initials": {"pages": "all"}})
    db.session.add(tpl)
    db.session.commit()
    assert "customer_name" in tpl.fields
    listing = client.get("/api/v1/templates", headers=h).json["data"]
    assert listing[0]["code"] == "SUB"

    body = sign_payload(ref="TPL-1", templateCode="SUB",
                        data={"customer_name": "Awa Koné", "contract_number": "TPL-1", "amount": "10,000"})
    body.pop("document")
    r = client.post("/api/v1/documents/sign-from-template", json=body, headers=H(h, "tpl"))
    assert r.status_code == 201, r.json
    signed = client.get(f"/api/v1/documents/{r.json['data']['documentId']}", headers=h).data
    text = PdfReader(io.BytesIO(signed)).pages[0].extract_text()
    assert "TPL-1" in text and "10,000" in text


# ---------------------------------------------------------------- OTP consent
def test_otp_flow(client, api_client):
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="OTP", consent={"mode": "otp"}), headers=H(h, "otp"))
    assert r.status_code == 202 and r.json["data"]["status"] == "awaiting_signature"
    doc_id, code = r.json["data"]["documentId"], r.json["data"]["debugOtp"]
    wrong = client.post(f"/api/v1/documents/{doc_id}/confirm", json={"otp": "000000" if code != "000000" else "111111"}, headers=h)
    assert wrong.status_code == 422
    ok = client.post(f"/api/v1/documents/{doc_id}/confirm", json={"otp": code}, headers=h)
    assert ok.status_code == 200 and ok.json["data"]["status"] == "deposited"
    ev = client.get(f"/api/v1/documents/{doc_id}/evidence", headers=h).json["data"]
    assert ev["signatures"][0]["consent"]["otpVerifiedAt"]


# ---------------------------------------------------------------- AC-04 retrieval & isolation
def test_retrieval_by_signatory_and_isolation(client, api_client, app):
    _, h = api_client
    for i in range(3):
        client.post("/api/v1/documents/sign", json=sign_payload(ref=f"R{i}", sid="C777"), headers=H(h, f"r{i}"))
    r = client.get("/api/v1/signatories/C777/documents?pageSize=2", headers=h)
    assert r.status_code == 200 and len(r.json["data"]) == 2 and r.json["pagination"]["total"] == 3
    doc_id = r.json["data"][0]["documentId"]

    other, secret = make_client("Other", "OTHER")
    db.session.commit()
    tok = client.post("/api/v1/auth/token", json={"client_id": other.client_key, "client_secret": secret}).json["access_token"]
    h2 = {"Authorization": f"Bearer {tok}"}
    assert client.get(f"/api/v1/documents/{doc_id}", headers=h2).status_code == 403
    assert client.get("/api/v1/signatories/C777/documents", headers=h2).status_code == 404


# ---------------------------------------------------------------- AC-06 BI
def test_oba_statistics(client, api_client):
    _, h = api_client
    # OBA: C1 signs on web, C2 signs on mobile, C3 awaits OTP on mobile; STANDARD customer C4 on web.
    client.post("/api/v1/documents/sign", json=sign_payload(ref="S1", sid="C1"), headers=H(h, "s1"))
    client.post("/api/v1/documents/sign", json=sign_payload(ref="S2", sid="C2", channel="mobile"), headers=H(h, "s2"))
    client.post("/api/v1/documents/sign", json=sign_payload(ref="S3", sid="C3", channel="mobile", consent={"mode": "otp"}), headers=H(h, "s3"))
    client.post("/api/v1/documents/sign", json=sign_payload(ref="S4", sid="C4", segment="STANDARD"), headers=H(h, "s4"))

    t = client.get("/api/v1/stats/oba-contracts", headers=h).json["data"]["total"]
    assert (t["customers"], t["customersSigned"], t["customersSignedPercent"]) == (3, 2, 66.67)
    by = {r["channel"]: r for r in client.get("/api/v1/stats/oba-contracts/by-channel", headers=h).json["data"]["byChannel"]}
    assert (by["web"]["customersSigned"], by["web"]["customers"]) == (1, 1)
    assert (by["mobile"]["customersSigned"], by["mobile"]["customers"], by["mobile"]["customersSignedPercent"]) == (1, 2, 50.0)
    s = client.get("/api/v1/stats/summary", headers=h).json["data"]["documents"]
    assert s["received"] == 4 and s["signed"] == 3 and s["awaitingSignature"] == 1


# ---------------------------------------------------------------- AC-08/09 certificate & quota
def test_certificate_info_and_quota(client, api_client, app):
    _, h = api_client
    info = client.get("/api/v1/certificate", headers=h).json["data"]
    assert info["status"] == "valid" and info["serialNumber"]
    cert = db.session.query(Certificate).filter_by(is_current=True).one()
    cert.volume_total = 1
    db.session.commit()
    assert client.post("/api/v1/documents/sign", json=sign_payload(ref="Q1"), headers=H(h, "q1")).status_code == 201
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="Q2"), headers=H(h, "q2"))
    assert r.status_code == 409 and r.json["error"]["code"] == "QUOTA_EXHAUSTED"
    usage = client.get("/api/v1/certificate/usage", headers=h).json["data"]
    assert usage["volumeUsed"] == 1 and usage["volumeRemaining"] == 0 and usage["documentsSigned"] == 1
    assert db.session.query(Document).filter_by(external_reference="Q2").one().status == "failed"
    assert db.session.query(Alert).filter(Alert.kind.like("cert_quota%")).count() >= 1


# ---------------------------------------------------------------- AC-07 deposit failure
def test_deposit_failure_then_retry(client, api_client, app, tmp_path):
    cid, h = api_client
    bad = DepositTarget(client_id=cid, name="Down SFTP", kind="sftp", host="127.0.0.1", port=1, username="u",
                        password="p", remote_path="/in")
    db.session.add(bad)
    db.session.commit()
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="DF", deposit={"targetId": bad.id}), headers=H(h, "df"))
    assert r.status_code == 201
    st = client.get(f"/api/v1/documents/{r.json['data']['documentId']}/status", headers=h).json["data"]
    assert st["status"] == "deposit_failed" and st["deposit"]["lastAttempt"]["status"] == "failed"
    assert db.session.query(Alert).filter_by(kind="deposit_failed").count() == 1

    good = db.session.query(DepositTarget).filter_by(client_id=cid, kind="directory").one()
    rr = client.post(f"/api/v1/documents/{st['documentId']}/deposit", json={"targetId": good.id}, headers=h)
    assert rr.status_code == 202
    st = client.get(f"/api/v1/documents/{st['documentId']}/status", headers=h).json["data"]
    assert st["status"] == "deposited"


# ---------------------------------------------------------------- batch
def test_batch_partial_success(client, api_client):
    _, h = api_client
    items = [{**sign_payload(ref="B1"), "idempotencyKey": "b1"},
             {**sign_payload(ref="B2", document=b64(b"junk")), "idempotencyKey": "b2"}]
    r = client.post("/api/v1/documents/sign/batch", json={"documents": items}, headers=h)
    assert r.status_code == 207
    assert r.json["data"]["succeeded"] == 1 and r.json["data"]["results"][1]["code"] == "INVALID_PDF"


# ---------------------------------------------------------------- audit & verification page
def test_audit_chain_and_public_pages(client, api_client, app):
    _, h = api_client
    d = client.post("/api/v1/documents/sign", json=sign_payload(), headers=H(h, "a1")).json["data"]
    ok, broken, n = audit.verify_chain()
    assert ok and n > 3
    token = d["verifyUrl"].rsplit("/", 1)[-1]
    page = client.get(f"/v/{token}")
    assert page.status_code == 200 and b"Authentic document" in page.data and b"Awa K." in page.data
    assert client.get(f"/api/v1/verify/{token}").json["data"]["valid"] is True

    from app.models import AuditLog

    row = db.session.query(AuditLog).order_by(AuditLog.id).first()
    row.action = "tampered"
    db.session.commit()
    assert audit.verify_chain()[0] is False


def test_console_login_and_pages(client, api_client):
    client.post("/api/v1/documents/sign", json=sign_payload(), headers=H(api_client[1], "w1"))
    page = client.get("/login")
    import re

    tok = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
    r = client.post("/login", data={"_csrf": tok, "email": "admin@test.local", "password": "password1234"})
    assert r.status_code == 302
    for path in ["/", "/bi/data", "/documents", "/sign", "/send", "/send/bulk", "/templates", "/certificate",
                 "/deposit-targets", "/organisations", "/organisations/new", "/platform/settings", "/users", "/audit",
                 "/alerts", "/outbox", "/dashboard/export.csv"]:
        assert client.get(path).status_code == 200, path

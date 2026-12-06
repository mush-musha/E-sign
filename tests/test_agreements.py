"""Agreement workflow (Adobe Sign-style features)."""
import base64
import io
from datetime import timedelta

from PIL import Image, ImageDraw
from pypdf import PdfReader

from app import storage
from app.extensions import db
from app.models import Client, Document, EmailMessage, Recipient, utcnow
from app.services import agreements, scheduler, verification

from .conftest import make_pdf


def drawn_png() -> str:
    img = Image.new("RGBA", (300, 100), (255, 255, 255, 0))
    ImageDraw.Draw(img).line([(10, 80), (80, 20), (150, 70), (290, 30)], fill=(15, 23, 42, 255), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def org(api_client) -> Client:
    return db.session.get(Client, api_client[0])


def recipients():
    return [
        {"name": "Awa Koné", "email": "awa@example.com", "role": "signer", "order": 1, "segment": "OBA"},
        {"name": "Yao Mensah", "email": "yao@example.com", "role": "approver", "order": 2},
        {"name": "Legal Team", "email": "legal@example.com", "role": "cc", "order": 3},
    ]


def test_sequential_agreement_completes_and_validates(app, api_client):
    doc = agreements.create(org(api_client), pdf=make_pdf(2), title="Loan agreement", recipients=recipients(),
                            initials=True, reminder_days=2)
    awa, yao, cc = doc.recipients
    assert (awa.status, yao.status, cc.status) == ("sent", "waiting", "waiting")  # sequential
    assert db.session.query(EmailMessage).filter_by(to_email="awa@example.com", kind="sign_request").count() == 1

    agreements.mark_viewed(awa, "10.0.0.1", "pytest")
    agreements.sign(awa, kind="drawn", value=drawn_png(), ip="10.0.0.1", ua="pytest", consent=True)
    assert yao.status == "sent" and doc.status == "out_for_signature"

    agreements.sign(yao, kind="", value="", ip="10.0.0.2", ua="pytest", consent=True)
    doc = db.session.get(Document, doc.id)
    assert doc.status == "deposited", doc.error_message  # sealed then deposited to the default folder
    assert cc.status == "copied"
    signed = storage.load(doc.signed_key)
    assert len(PdfReader(io.BytesIO(signed)).pages) == 4  # 2 pages + signature page + certificate of completion
    text = PdfReader(io.BytesIO(signed)).pages[-1].extract_text()
    assert "Certificate of completion" in text and "awa@example.com" in text
    assert verification.validate(signed)["valid"] is True
    kinds = {(m.to_email, m.kind) for m in db.session.query(EmailMessage)}
    assert ("legal@example.com", "completed") in kinds and ("awa@example.com", "completed") in kinds


def test_parallel_typed_with_placement(app, api_client):
    rec = [{"name": "A One", "email": "a@x.io", "placement": {"page": 1, "x": 40, "y": 600}},
           {"name": "B Two", "email": "b@x.io"}]
    doc = agreements.create(org(api_client), pdf=make_pdf(1), title="NDA", recipients=rec, routing="parallel")
    a, b = doc.recipients
    assert a.status == b.status == "sent"
    agreements.sign(b, kind="typed", value="B Two", ip=None, ua=None, consent=True)
    agreements.sign(a, kind="typed", value="A One", ip=None, ua=None, consent=True)
    doc = db.session.get(Document, doc.id)
    assert doc.status in ("signed", "deposited")
    # placed signer on page 1, the other on the signature page
    assert len(PdfReader(io.BytesIO(storage.load(doc.signed_key))).pages) == 3


def test_decline_delegate_cancel_and_auth(app, api_client):
    o = org(api_client)
    d1 = agreements.create(o, pdf=make_pdf(), title="Decline me", recipients=recipients()[:1])
    agreements.decline(d1.recipients[0], "Wrong amount", "1.2.3.4")
    assert db.session.get(Document, d1.id).status == "declined"

    d2 = agreements.create(o, pdf=make_pdf(), title="Delegate me", recipients=recipients()[:1])
    new = agreements.delegate(d2.recipients[0], "Deputy", "deputy@example.com", None)
    assert d2.recipients[0].status == "delegated" and new.status == "sent"
    agreements.sign(new, kind="typed", value="Deputy", ip=None, ua=None, consent=True)
    assert db.session.get(Document, d2.id).status in ("signed", "deposited")

    d3 = agreements.create(o, pdf=make_pdf(), title="Cancel me", recipients=recipients()[:1])
    agreements.cancel(d3, "Superseded", "test")
    assert db.session.get(Document, d3.id).status == "cancelled"

    d4 = agreements.create(o, pdf=make_pdf(), title="Code", recipients=[
        {"name": "C", "email": "c@x.io", "authMethod": "access_code", "accessCode": "4821"}])
    r = d4.recipients[0]
    assert agreements.check_auth(r, "0000") is False and agreements.check_auth(r, "4821") is True

    d5 = agreements.create(o, pdf=make_pdf(), title="OTP", recipients=[{"name": "D", "email": "d@x.io", "authMethod": "email_otp"}])
    agreements.issue_email_otp(d5.recipients[0])
    assert db.session.query(EmailMessage).filter_by(to_email="d@x.io", kind="otp").count() == 1


def test_scheduler_reminds_and_expires(app, api_client):
    o = org(api_client)
    d = agreements.create(o, pdf=make_pdf(), title="Remind", recipients=recipients()[:1], reminder_days=1)
    r = d.recipients[0]
    r.sent_at = utcnow() - timedelta(days=2)
    e = agreements.create(o, pdf=make_pdf(), title="Expire", recipients=recipients()[:1])
    e.expires_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    out = scheduler.tick()
    assert out["reminded"] == 1 and out["expired"] == 1
    assert db.session.get(Document, e.id).status == "expired"
    assert db.session.query(EmailMessage).filter_by(kind="reminder").count() == 1


def test_org_quota_blocks_completion(app, api_client):
    o = org(api_client)
    o.signature_quota, o.signatures_used = 1, 1
    db.session.commit()
    d = agreements.create(o, pdf=make_pdf(), title="Over quota", recipients=recipients()[:1])
    agreements.sign(d.recipients[0], kind="typed", value="Awa", ip=None, ua=None, consent=True)
    d = db.session.get(Document, d.id)
    assert d.status == "failed" and d.error_code == "QUOTA_EXHAUSTED"

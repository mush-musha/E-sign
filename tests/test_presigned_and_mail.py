"""PDFs that were already digitally signed elsewhere, and instant e-mail delivery."""
import io

from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign import fields, signers
from pyhanko.sign.fields import MDPPerm, SigFieldSpec
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pypdf import PdfReader

from app import storage
from app.cli import generate_dev_pki
from app.extensions import db
from app.models import Document, EmailMessage, MailConfig
from app.services import agreements, mailer, pdf_tools

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def presigned_pdf(tmp_path, certify=True) -> bytes:
    p12, _ = generate_dev_pki(b"x", "Ministry")
    (tmp_path / "o.p12").write_bytes(p12)
    s = signers.SimpleSigner.load_pkcs12(str(tmp_path / "o.p12"), passphrase=b"x")
    w = IncrementalPdfFileWriter(io.BytesIO(make_pdf(2, "FIS DRY REPORT")))
    fields.append_signature_field(w, SigFieldSpec("Sig1", on_page=0, box=(72, 600, 272, 660)))
    meta = signers.PdfSignatureMetadata(field_name="Sig1", certify=certify, docmdp_permissions=MDPPerm.FILL_FORMS)
    return signers.sign_pdf(w, meta, signer=s).getvalue()


def test_agreement_on_a_presigned_pdf_is_sealed(app, api_client, tmp_path):
    _, _, org = _org_admin(app, api_client)
    original = presigned_pdf(tmp_path)
    assert pdf_tools.count_signatures(original) == 1
    doc = agreements.create(org, pdf=original, title="FIS DRY REPORT-1",
                            recipients=[{"name": "mush", "email": "mush@x.tg"}])
    r = doc.recipients[0]
    pub = app.test_client()
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": "mush", "consent": "on"})
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited"), doc.error_message
    signed = storage.load(doc.signed_key)
    sigs = PdfFileReader(io.BytesIO(signed)).embedded_signatures
    assert [s.field_name for s in sigs] == ["CATICS_SIGN"]  # our certification is now the only signature
    text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(signed)).pages)
    assert "Earlier signatures" in text and "kept as images" in text
    assert storage.load(doc.original_key) == original  # the original stays unchanged


def test_retry_sealing_after_failure(app, api_client, monkeypatch):
    c, _, org = _org_admin(app, api_client)
    from app.services import signing

    real = signing.seal_pdf
    monkeypatch.setattr(agreements, "seal_pdf", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("TSA down")))
    doc = agreements.create(org, pdf=make_pdf(1), title="Retry me", recipients=[{"name": "Ama Doe", "email": "a@x.tg"}])
    r = doc.recipients[0]
    pub = app.test_client()
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": "Ama Doe", "consent": "on"})
    db.session.refresh(doc)
    assert doc.status == "failed"
    page = c.get(f"/documents/{doc.public_id}")
    assert b"Try sealing again" in page.data
    monkeypatch.setattr(agreements, "seal_pdf", real)
    c.post(f"/documents/{doc.public_id}/retry-seal", data={"_csrf": _tok(c, f"/documents/{doc.public_id}")})
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited") and doc.error_code is None


def test_wizard_warns_about_existing_signatures(app, api_client, tmp_path):
    c, _, _ = _org_admin(app, api_client)
    r = c.post("/send", data={"_csrf": _tok(c, "/send"), "source": "upload", "title": "Signed report",
                              "pdf": [(io.BytesIO(presigned_pdf(tmp_path)), "r.pdf")]},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"already carries 1 digital signature" in r.data


def test_mail_headers_reuse_and_no_double_send(app, api_client, monkeypatch):
    _, boss, org = _org_admin(app, api_client)
    db.session.add(MailConfig(client_id=None, host="smtp.test", port=587, security="starttls",
                              from_email="no-reply@catics.tg", enabled=True))
    db.session.commit()
    sent, connects = [], []

    class FakeSMTP:
        def __init__(self, *a, **k):
            connects.append(1)

        def starttls(self, **k):
            pass

        def login(self, *a):
            pass

        def send_message(self, m):
            sent.append(m)

        def quit(self):
            pass

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer, "_local", type("L", (), {})())
    for i in range(3):
        mailer.send(to_email=f"p{i}@x.tg", to_name=None, subject="Hi", template="notice", kind="test",
                    heading="H", paragraphs=["x"])
    assert len(sent) == 3 and len(connects) == 1  # one connection for the burst
    assert sent[0]["Message-ID"].endswith("@catics.tg>") and sent[0]["Date"]
    m = db.session.query(EmailMessage).filter_by(to_email="p0@x.tg").one()
    assert m.status == "sent" and m.delivery_seconds is not None
    assert mailer.deliver(m.id) is False and len(sent) == 3  # already sent: never twice

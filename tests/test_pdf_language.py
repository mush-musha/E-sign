"""The signature page and certificate inside the signed PDF follow the document language."""
import io

from pypdf import PdfReader

from app import storage
from app.extensions import db
from app.models import Document
from app.services import agreements

from .conftest import b64, make_pdf, sign_payload
from .test_features_v3 import _org_admin, _tok


def _text(pdf: bytes) -> str:
    return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf)).pages)


def _complete(app, org, **kw):
    doc = agreements.create(org, pdf=make_pdf(1), title="Bail", recipients=[{"name": "Awa Koné", "email": "awa@x.tg"}], **kw)
    r = doc.recipients[0]
    pub = app.test_client()
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": "Awa Koné", "consent": "on"})
    db.session.refresh(doc)
    return doc


def test_certificate_in_french_for_french_organisation(app, api_client):
    _, _, org = _org_admin(app, api_client)
    org.language = "fr"
    db.session.commit()
    doc = _complete(app, org)
    text = _text(storage.load(doc.signed_key))
    for phrase in ("Certificat d'achèvement", "Destinataires", "Historique des événements", "Envoyé le",
                   "Signé le", "vérification d'identité", "Envoyé aux destinataires", "ID du document"):
        assert phrase in text, phrase
    assert "Certificate of completion" not in text and "Event history" not in text
    assert any(m in text for m in ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.",
                                   "oct.", "nov.", "déc."))


def test_document_language_overrides_and_english_default(app, api_client):
    _, _, org = _org_admin(app, api_client)
    en = _complete(app, org)
    assert "Certificate of completion" in _text(storage.load(en.signed_key))
    fr = _complete(app, org, pdf_language="fr")
    assert "Certificat d'achèvement" in _text(storage.load(fr.signed_key))
    # the audit report can be downloaded in the other language
    c, _, _ = _org_admin(app, api_client, email="x@acme.test")
    rep = c.get(f"/documents/{fr.public_id}/file/audit-report?lang=en")
    assert "Certificate of completion" in _text(rep.data)


def test_api_signature_block_in_french(client, api_client):
    _, h = api_client
    body = sign_payload(language="fr")
    body["signatureAppearance"].update({"page": 1, "x": 36, "y": 600})
    r = client.post("/api/v1/documents/sign", json=body, headers={**h, "Idempotency-Key": "fr1"})
    assert r.status_code == 201, r.json
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    text = _text(storage.load(doc.signed_key))
    assert "Signé électroniquement par" in text and "Motif" in text and "Lieu" in text

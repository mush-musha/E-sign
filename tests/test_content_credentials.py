"""PDFs carrying C2PA "Content Credentials" (added by AI tools and some editors) are accepted
with the credentials removed; any other attachment is still refused."""
import io

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject

from app.errors import ApiError
from app.services import pdf_tools

from .conftest import make_pdf


def _with_attachment(subtype: str | None, name="Content Credentials", af=True) -> bytes:
    w = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf())))
    w.add_attachment(name, b"JUMBF-manifest-data" * 500)
    spec = w._root_object["/Names"]["/EmbeddedFiles"]["/Names"][1]
    if subtype:
        spec.get_object()["/EF"]["/F"].get_object()[NameObject("/Subtype")] = NameObject(subtype)
    if af:
        w._root_object[NameObject("/AF")] = ArrayObject([spec])
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_content_credentials_are_removed():
    data = _with_attachment("/application#2Fc2pa")
    cleaned = pdf_tools.strip_content_credentials(data)
    assert b"JUMBF-manifest-data" not in cleaned
    root = PdfReader(io.BytesIO(cleaned)).trailer["/Root"]
    assert "/Names" not in root and "/AF" not in root
    assert pdf_tools.validate_pdf(data, 20).page_count == 2          # validation tolerates them
    assert pdf_tools.validate_pdf(cleaned, 20).page_count == 2


def test_other_attachments_still_refused():
    data = _with_attachment("/application#2Fpdf", name="invoice.pdf")
    assert pdf_tools.strip_content_credentials(data) is data
    with pytest.raises(ApiError) as e:
        pdf_tools.validate_pdf(data, 20)
    assert e.value.code == "UNSAFE_PDF"


def test_plain_pdf_untouched():
    data = make_pdf()
    assert pdf_tools.strip_content_credentials(data) is data


def test_api_accepts_and_stores_cleaned_pdf(app, client, api_client):
    import base64

    from app import storage
    from app.extensions import db
    from app.models import Document
    from app.security import sha256_hex

    from .conftest import sign_payload

    _, h = api_client
    data = _with_attachment("/application#2Fc2pa")
    r = client.post("/api/v1/documents/sign", json=sign_payload(document=base64.b64encode(data).decode()),
                    headers={**h, "Idempotency-Key": "c2pa-1"})
    assert r.status_code == 201, r.json
    doc = db.session.query(Document).one()
    stored = storage.load(doc.original_key)
    assert b"JUMBF-manifest-data" not in stored and doc.original_sha256 == sha256_hex(stored)

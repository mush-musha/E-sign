import base64
import io
import os

import pytest
from reportlab.pdfgen import canvas

from app import create_app
from app.cli import generate_dev_pki, make_client
from app.extensions import db as _db
from app.models import DepositTarget, User
from app.services import pki


def make_pdf(pages: int = 2, text: str = "Test contract") -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(72, 760, f"{text} – page {i + 1}")
        c.showPage()
    c.save()
    return buf.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture(scope="session")
def pki_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    p12, _ = generate_dev_pki(b"testpass", "Test Org")
    (d / "signer.p12").write_bytes(p12)
    return d


@pytest.fixture()
def app(tmp_path, pki_dir):
    url = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    app = create_app(
        SQLALCHEMY_DATABASE_URI=url,
        STORAGE_DIR=str(tmp_path / "storage"),
        SIGNING_P12_PATH=str(pki_dir / "signer.p12"),
        SIGNING_P12_PASSWORD="testpass",
        BACKGROUND_INLINE=True,
        OTP_DEBUG=True,
        DEPOSIT_MAX_ATTEMPTS=2,
        CERT_VOLUME_TOTAL=1000,
        TESTING=True,
        SECRET_KEY="test-secret",
    )
    from flask import g

    @app.before_request
    def _fresh_login_state():
        # Tests keep one app context open, so Flask-Login's per-request cache in `g` must be reset.
        g.pop("_login_user", None)

    with app.app_context():
        _db.drop_all()
        _db.create_all()
        pki.reset_signer_cache()
        pki.sync_certificate_from_keystore()
        admin = User(email="admin@test.local", name="Admin", role="superadmin")
        admin.set_password("password1234")
        _db.session.add(admin)
        _db.session.commit()
        yield app
        _db.session.remove()
        _db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def api_client(app, tmp_path):
    """Returns (client_model_id, auth headers) with a default directory deposit target."""
    c, secret = make_client("Acme Insurance", "ACME")
    _db.session.add(DepositTarget(client_id=c.id, name="Folder", kind="directory",
                                  remote_path=str(tmp_path / "deposit"), is_default=True))
    _db.session.commit()
    tc = app.test_client()
    r = tc.post("/api/v1/auth/token", json={"client_id": c.client_key, "client_secret": secret})
    assert r.status_code == 200, r.json
    return c.id, {"Authorization": f"Bearer {r.json['access_token']}"}


def sign_payload(ref="CTR-1", sid="C001", segment="OBA", channel="web", **extra):
    body = {
        "externalReference": ref,
        "channel": channel,
        "document": b64(make_pdf()),
        "signatory": {"signatoryId": sid, "fullName": "Awa Koné", "segment": segment, "phone": "+2250700000000"},
        "signatureAppearance": {"reason": "Contract acceptance", "location": "Abidjan"},
    }
    body.update(extra)
    return body

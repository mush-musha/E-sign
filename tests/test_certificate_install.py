"""No certificate installed: sealing fails clearly; uploading one (or a test one) seals the waiting documents."""
import io

from app.cli import generate_dev_pki
from app.extensions import db
from app.models import Document
from app.services import agreements, pki

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok
from .test_tenancy import login


def _signed_but_unsealed(app, api_client, tmp_path):
    _, _, org = _org_admin(app, api_client)
    app.config["SIGNING_P12_PATH"] = str(tmp_path / "pki" / "signer.p12")   # nothing there yet
    pki.reset_signer_cache()
    doc = agreements.create(org, pdf=make_pdf(1), title="tst1.docx", recipients=[{"name": "Ama Doe", "email": "a@x.tg"}])
    r = doc.recipients[0]
    pub = app.test_client()
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": "Ama Doe", "consent": "on"})
    db.session.refresh(doc)
    assert doc.status == "failed" and doc.error_code == "SIGNING_FAILED"
    assert "Settings › Certificate" in doc.error_message
    return doc


def _admin(app):
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    return c


def test_upload_certificate_seals_waiting_documents(app, api_client, tmp_path):
    doc = _signed_but_unsealed(app, api_client, tmp_path)
    c = _admin(app)
    page = c.get("/certificate").data
    assert b"No signing certificate is installed" in page and b"1 document waiting" in page

    p12, _ = generate_dev_pki(b"file-password", "Real Org")
    tok = _tok(c, "/certificate")
    r = c.post("/certificate", data={"_csrf": tok, "action": "upload", "password": "wrong",
                                     "p12": (io.BytesIO(p12), "cert.p12")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"check the password" in r.data
    r = c.post("/certificate", data={"_csrf": tok, "action": "upload", "password": "file-password",
                                     "p12": (io.BytesIO(p12), "cert.pfx")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"Certificate installed" in r.data and b"1 sealed" in r.data
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited") and doc.error_code is None
    assert pki.is_installed() and "Real Org" in pki.current_certificate().subject


def test_temporary_test_certificate(app, api_client, tmp_path):
    doc = _signed_but_unsealed(app, api_client, tmp_path)
    c = _admin(app)
    r = c.post("/certificate", data={"_csrf": _tok(c, "/certificate"), "action": "test_cert"}, follow_redirects=True)
    assert b"Temporary test certificate created" in r.data
    assert b"temporary test certificate is in use" in r.data
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited")


def test_replaced_file_is_picked_up_without_restart(app, tmp_path):
    app.config["SIGNING_P12_PATH"] = str(tmp_path / "k" / "signer.p12")
    pki.reset_signer_cache()
    first = pki.create_test_certificate("One")
    s1 = pki.get_signer()
    import os
    import time

    p12, _ = generate_dev_pki(b"pw", "Two")
    time.sleep(0.01)
    pki.install_keystore(p12, "pw")
    os.utime(app.config["SIGNING_P12_PATH"])
    assert pki.get_signer() is not s1 and pki.current_certificate().serial_number != first.serial_number

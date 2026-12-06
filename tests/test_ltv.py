"""Trusted timestamps and long-term validation (PAdES B-LTA)."""
from datetime import datetime, timedelta, timezone

import pytest
from asn1crypto import keys as ak, x509 as ax
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pyhanko.sign.timestamps.dummy_client import DummyTimeStamper

from app import storage
from app.extensions import db
from app.models import Document, Setting
from app.services import ltv

from .conftest import b64, sign_payload


def make_tsa(days=3650):
    now = datetime.now(timezone.utc)
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test TSA")])
    c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
         .not_valid_after(now + timedelta(days=days))
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
         .sign(k, hashes.SHA256()))
    cert = ax.Certificate.load(c.public_bytes(serialization.Encoding.DER))
    key = ak.PrivateKeyInfo.load(k.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
    return DummyTimeStamper(tsa_cert=cert, tsa_key=key), cert


@pytest.fixture()
def tsa(app):
    stamper, cert = make_tsa()
    app.config["TEST_TIMESTAMPER"] = stamper
    app.config["TEST_TRUST_ROOTS"] = [cert]
    yield stamper
    app.config.pop("TEST_TIMESTAMPER", None)
    app.config.pop("TEST_TRUST_ROOTS", None)


def H(h, k):
    return {**h, "Idempotency-Key": k}


def test_api_signature_is_long_term(client, api_client, tsa):
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(), headers=H(h, "ltv1"))
    assert r.status_code == 201, r.json
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    assert doc.ltv_level == "PAdES-B-LTA" and doc.timestamped
    assert doc.ltv_renew_by is not None  # renew before the TSA certificate expires
    pdf = storage.load(doc.signed_key)
    info = ltv.inspect(pdf)
    assert info["dss"] and len(info["documentTimestamps"]) == 1 and info["signatures"] == 1

    v = client.post("/api/v1/verify", json={"document": b64(pdf)}).json["data"]
    assert v["valid"] is True and v["level"] == "PAdES-B-LTA"
    assert v["documentTimestamps"][0]["valid"] is True
    assert v["signatures"][0]["modificationLevel"] == "LTA_UPDATES"


def test_level_setting_timestamp_only(client, api_client, tsa):
    Setting.put("signature_level", "T")
    db.session.commit()
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="T1"), headers=H(h, "ltv2"))
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    assert doc.ltv_level == "PAdES-B-T"
    assert doc.ltv_renew_by is None


def test_without_tsa_signs_basic(client, api_client):
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="B1"), headers=H(h, "ltv3"))
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    assert doc.ltv_level == "PAdES-B-B" and not doc.timestamped


def test_upgrade_and_renewal_keep_old_hash_verifiable(app, client, api_client):
    _, h = api_client
    r = client.post("/api/v1/documents/sign", json=sign_payload(ref="U1"), headers=H(h, "ltv4"))
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    old_hash = doc.signed_sha256
    assert doc.ltv_level == "PAdES-B-B"

    # Turn timestamps on, then upgrade older documents.
    stamper, cert = make_tsa(days=200)  # expires within LTV_RENEW_DAYS -> renewal due right away
    app.config["TEST_TIMESTAMPER"], app.config["TEST_TRUST_ROOTS"] = stamper, [cert]
    try:
        assert ltv.renew_due(upgrade=True) == 1
        db.session.refresh(doc)
        assert doc.ltv_level == "PAdES-B-LTA" and doc.signed_sha256 != old_hash
        assert old_hash in doc.archive_hashes
        first_lta = doc.signed_sha256

        # The TSA certificate expires in 200 days: the scheduler renews the archive timestamp.
        assert ltv.renew_due() == 1
        db.session.refresh(doc)
        pdf = storage.load(doc.signed_key)
        assert len(ltv.inspect(pdf)["documentTimestamps"]) == 2
        assert first_lta in doc.archive_hashes

        v = client.post("/api/v1/verify", json={"document": b64(pdf)}).json["data"]
        assert v["valid"] is True and len(v["documentTimestamps"]) == 2
        # an old copy someone kept is still recognised as ours
        from app.services import verification

        assert db.session.query(Document).filter(Document.archive_hashes.contains(old_hash)).count() == 1
        assert verification.validate(b"%PDF-1.4 not really")["knownDocument"] is None
    finally:
        app.config.pop("TEST_TIMESTAMPER", None)
        app.config.pop("TEST_TRUST_ROOTS", None)


def test_settings_page(client, tsa):
    from .test_tenancy import csrf, login

    login(client, "admin@test.local", "password1234")
    page = client.get("/settings/signatures")
    assert page.status_code == 200 and b"No timestamp authority" in page.data
    r = client.post("/settings/signatures", data={"_csrf": csrf(client, "/settings/signatures"),
                                                    "preset": "digicert", "level": "LTA",
                                                    "action": "save"}, follow_redirects=True)
    assert r.status_code == 200
    assert Setting.get("tsa_url") == "http://timestamp.digicert.com"
    assert b"Long-term validity is on" in client.get("/settings/signatures").data
    ok, info = ltv.test_timestamp()  # the test stamper answers
    assert ok, info

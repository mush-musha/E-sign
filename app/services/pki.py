"""Signing key access and certificate bookkeeping (FR-SIG-01, FR-SIG-12/13, FR-CRT-*).

Development uses a PKCS#12 file. In production, replace `get_signer()` with a
pyHanko PKCS#11 signer pointing at the HSM; nothing else changes.
"""
from __future__ import annotations

import hashlib
import threading
from datetime import timezone
from pathlib import Path

from asn1crypto import x509 as asn1_x509
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from flask import current_app
from pyhanko.sign import signers
from sqlalchemy import text, update

from ..errors import api_error
from ..extensions import db
from ..models import Alert, Certificate, Client

_lock = threading.Lock()
_signer_cache: dict[str, signers.SimpleSigner] = {}


def get_signer() -> signers.SimpleSigner:
    path = current_app.config["SIGNING_P12_PATH"]
    with _lock:
        if not Path(path).exists():
            _signer_cache.pop(path, None)
            raise api_error("CERT_NOT_CONFIGURED",
                            "No signing certificate is installed yet. A super admin can upload one (or create a "
                            "temporary test certificate) under Settings › Certificate.")
        stamp = f"{path}:{Path(path).stat().st_mtime_ns}"  # a replaced file is picked up by every process
        if stamp not in _signer_cache:
            signer = signers.SimpleSigner.load_pkcs12(
                path, passphrase=current_app.config["SIGNING_P12_PASSWORD"].encode()
            )
            if signer is None:
                raise api_error("CERT_NOT_CONFIGURED", "Could not open the PKCS#12 file (wrong password?).")
            for k in [k for k in _signer_cache if k.startswith(f"{path}:")]:
                del _signer_cache[k]
            _signer_cache[stamp] = signer
        return _signer_cache[stamp]


def is_installed() -> bool:
    return Path(current_app.config["SIGNING_P12_PATH"]).exists()


def _write_keystore(p12: bytes) -> Path:
    import os

    path = Path(current_app.config["SIGNING_P12_PATH"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():  # keep the previous one
        from ..models import utcnow

        path.rename(path.with_name(f"{path.stem}-{utcnow():%Y%m%d%H%M%S}.p12.old"))
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(p12)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    reset_signer_cache()
    return path


def install_keystore(data: bytes, password: str) -> Certificate:
    """Install an uploaded PKCS#12 (.p12/.pfx). It is re-encrypted with SIGNING_P12_PASSWORD, so the
    file's own password does not need to be configured anywhere."""
    from cryptography.hazmat.primitives.serialization import pkcs12

    try:
        key, cert, extra = pkcs12.load_key_and_certificates(data, (password or "").encode() or None)
    except ValueError as exc:
        raise api_error("VALIDATION_ERROR", "Could not open the file: check the password (and that it is a "
                                            ".p12 / .pfx file).", "p12") from exc
    if key is None or cert is None:
        raise api_error("VALIDATION_ERROR", "The file must contain the private key and its certificate.", "p12")
    from datetime import datetime

    if cert.not_valid_after_utc < datetime.now(timezone.utc):
        raise api_error("VALIDATION_ERROR", f"This certificate expired on {cert.not_valid_after_utc:%d %b %Y}.", "p12")
    name = cert.subject.rfc4514_string().encode()[:200]
    p12 = pkcs12.serialize_key_and_certificates(
        name, key, cert, extra or None,
        serialization.BestAvailableEncryption(current_app.config["SIGNING_P12_PASSWORD"].encode()))
    _write_keystore(p12)
    return sync_certificate_from_keystore()


def create_test_certificate(org: str = "CATICS") -> Certificate:
    """A self-made certificate so sealing works before the real one arrives. Not legally valid."""
    from ..cli import generate_dev_pki

    p12, ca_pem = generate_dev_pki(current_app.config["SIGNING_P12_PASSWORD"].encode(), f"{org} (TEST)")
    path = _write_keystore(p12)
    (path.parent / "dev-root-ca.pem").write_bytes(ca_pem)
    return sync_certificate_from_keystore()


def is_test_certificate(cert: Certificate | None) -> bool:
    return bool(cert and "CATICS Development CA" in (cert.issuer or ""))


def reset_signer_cache() -> None:
    with _lock:
        _signer_cache.clear()


def trust_roots() -> list[asn1_x509.Certificate]:
    """Certificates trusted when validating signatures: the chain shipped in the PKCS#12."""
    signer = get_signer()
    roots = list(signer.cert_registry)
    return roots or [signer.signing_cert]


def sync_certificate_from_keystore() -> Certificate:
    """Register the key-store certificate in the DB and make it the current one."""
    signer = get_signer()
    der = signer.signing_cert.dump()
    cert = x509.load_der_x509_certificate(der)
    serial = format(cert.serial_number, "X")
    row = db.session.query(Certificate).filter_by(serial_number=serial).one_or_none()
    if row is None:
        row = Certificate(
            serial_number=serial,
            fingerprint=hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
            subject=cert.subject.rfc4514_string(),
            issuer=cert.issuer.rfc4514_string(),
            valid_from=cert.not_valid_before_utc,
            valid_to=cert.not_valid_after_utc,
            volume_total=current_app.config["CERT_VOLUME_TOTAL"],
        )
        db.session.add(row)
    db.session.query(Certificate).filter(Certificate.serial_number != serial).update({"is_current": False})
    row.is_current = True
    db.session.commit()
    return row


def current_certificate() -> Certificate | None:
    return db.session.query(Certificate).filter_by(is_current=True).one_or_none()


def reserve_signature(client_id: int | None = None) -> Certificate:
    """Check validity and atomically consume one unit of signature volume
    (platform certificate volume and, when set, the organisation's quota)."""
    cert = current_certificate()
    if cert is None:
        try:
            cert = sync_certificate_from_keystore()
        except Exception as exc:  # noqa: BLE001
            if hasattr(exc, "code"):
                raise
            raise api_error("CERT_NOT_CONFIGURED") from exc
    status = cert.validity_status
    if status == "revoked":
        raise api_error("CERT_REVOKED")
    if status in ("expired", "not_yet_valid"):
        raise api_error("CERT_EXPIRED")
    result = db.session.execute(
        update(Certificate)
        .where(Certificate.id == cert.id, Certificate.volume_used < Certificate.volume_total)
        .values(volume_used=Certificate.volume_used + 1)
    )
    if result.rowcount == 0:
        db.session.rollback()
        raise_alert("cert_quota_exhausted", "critical", f"Certificate {cert.serial_number}: signature volume exhausted.")
        raise api_error("QUOTA_EXHAUSTED")
    if client_id is not None:
        org = db.session.execute(
            update(Client)
            .where(Client.id == client_id,
                   (Client.signature_quota.is_(None)) | (Client.signatures_used < Client.signature_quota))
            .values(signatures_used=Client.signatures_used + 1)
        )
        if org.rowcount == 0:
            db.session.rollback()
            raise_alert(f"org_quota_exhausted:{client_id}", "critical",
                        "The organisation's signature quota is exhausted.", kind="org_quota", client_id=client_id)
            raise api_error("QUOTA_EXHAUSTED", "Your organisation's signature quota is exhausted. Contact the platform administrator.")
    db.session.commit()
    db.session.refresh(cert)
    return cert


def release_signature(cert_id: int, client_id: int | None = None) -> None:
    """Give back a reserved unit when signing failed after reservation."""
    db.session.execute(
        update(Certificate)
        .where(Certificate.id == cert_id, Certificate.volume_used > 0)
        .values(volume_used=Certificate.volume_used - 1)
    )
    if client_id is not None:
        db.session.execute(update(Client).where(Client.id == client_id, Client.signatures_used > 0)
                           .values(signatures_used=Client.signatures_used - 1))
    db.session.commit()


def record_signed(cert_id: int) -> None:
    db.session.execute(
        update(Certificate).where(Certificate.id == cert_id).values(documents_signed=Certificate.documents_signed + 1)
    )


def check_alerts(cert: Certificate) -> None:
    """Raise quota / expiry alerts (FR-CRT-06)."""
    pct = current_app.config["CERT_ALERT_PERCENT"]
    if cert.volume_total and cert.volume_remaining * 100 <= cert.volume_total * pct:
        raise_alert(
            f"cert_quota_low:{cert.serial_number}:{cert.volume_total}",
            "warning",
            f"Certificate {cert.serial_number}: only {cert.volume_remaining} of {cert.volume_total} signatures left.",
            kind="cert_quota",
        )
    days = cert.days_to_expiry
    if 0 <= days <= current_app.config["CERT_EXPIRY_ALERT_DAYS"]:
        raise_alert(
            f"cert_expiry:{cert.serial_number}",
            "warning",
            f"Certificate {cert.serial_number} expires in {days} days ({cert.valid_to.astimezone(timezone.utc):%Y-%m-%d}).",
            kind="cert_expiry",
        )


def raise_alert(dedupe_key: str, severity: str, message: str, kind: str | None = None,
                client_id: int | None = None) -> None:
    """Store an alert and notify (see services.alerts)."""
    from . import alerts

    alerts.raise_alert(dedupe_key, severity, message, kind=kind, client_id=client_id)


def db_is_postgres() -> bool:
    return db.engine.dialect.name == "postgresql"


def ping_db() -> bool:
    db.session.execute(text("SELECT 1"))
    return True

"""Trusted timestamps and long-term validation (PAdES B-T / B-LT / B-LTA).

* B-T   – the signature carries an RFC 3161 timestamp from a timestamp authority (TSA).
* B-LTA – additionally, the certificate chains and revocation data (OCSP / CRL) are embedded
          in the PDF's Document Security Store and the whole file is covered by a document
          timestamp. A reader can then check the signature years later, after the signing
          certificate has expired or its CA has gone offline.

The archive timestamp must be renewed before the TSA certificate that issued the latest one
expires; `renew_due()` does this from the scheduler and `flask ltv-renew` by hand.
"""
from __future__ import annotations

import io
from datetime import timedelta
from pathlib import Path

from flask import current_app
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign import signers
from pyhanko.sign.timestamps import HTTPTimeStamper
from pyhanko.sign.validation import add_validation_info, validate_pdf_timestamp
from pyhanko_certvalidator import ValidationContext

from ..extensions import db
from ..models import Setting, utcnow

LEVELS = {
    "LTA": "Long-term (PAdES B-LTA) – recommended",
    "T": "Timestamp only (PAdES B-T)",
    "B": "Basic (PAdES B-B) – no timestamp",
}

# Well-known RFC 3161 services. Free services are fine for testing; for production use your
# certificate provider's TSA or a qualified one.
TSA_PRESETS = {
    "digicert": ("DigiCert", "http://timestamp.digicert.com"),
    "sectigo": ("Sectigo", "http://timestamp.sectigo.com"),
    "globalsign": ("GlobalSign", "http://timestamp.globalsign.com/tsa/r6advanced1"),
    "freetsa": ("FreeTSA (testing)", "https://freetsa.org/tsr"),
}


# --------------------------------------------------------------------------- configuration
def tsa_url() -> str:
    return (Setting.get("tsa_url") or current_app.config.get("TSA_URL") or "").strip()


def level() -> str:
    """Wanted signature level: LTA (default), T or B."""
    value = (Setting.get("signature_level") or current_app.config.get("SIGNATURE_LEVEL") or "LTA").upper()
    return value if value in LEVELS else "LTA"


def timestamper():
    """The configured timestamp client, or None."""
    test = current_app.config.get("TEST_TIMESTAMPER")
    if test is not None:
        return test
    url = tsa_url()
    if not url:
        return None
    user = Setting.get("tsa_username") or current_app.config.get("TSA_USERNAME") or ""
    auth = None
    if user:
        from ..security import decrypt_bytes

        saved = Setting.get("tsa_password")
        password = decrypt_bytes(saved.encode()).decode() if saved else current_app.config.get("TSA_PASSWORD", "")
        auth = (user, password)
    return HTTPTimeStamper(url, timeout=20, auth=auth)


def extra_roots() -> list:
    """Additional trusted roots: EXTRA_TRUST_ROOTS (a PEM bundle) and test roots."""
    from asn1crypto import pem, x509 as asn1_x509

    roots = list(current_app.config.get("TEST_TRUST_ROOTS") or [])
    path = current_app.config.get("EXTRA_TRUST_ROOTS")
    if path and Path(path).exists():
        data = Path(path).read_bytes()
        for _, _, der in pem.unarmor(data, multiple=True):
            roots.append(asn1_x509.Certificate.load(der))
    return roots


_SYSTEM_ROOTS: list = []


def system_roots() -> list:
    """Public root CAs (Mozilla list shipped with certifi) – the roots of commercial TSAs and CAs."""
    if not _SYSTEM_ROOTS:
        try:
            import certifi
            from asn1crypto import pem, x509 as asn1_x509

            for _, _, der in pem.unarmor(Path(certifi.where()).read_bytes(), multiple=True):
                try:
                    _SYSTEM_ROOTS.append(asn1_x509.Certificate.load(der))
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
    return list(_SYSTEM_ROOTS)


def trust_roots() -> list:
    from . import pki

    try:
        own = pki.trust_roots()
    except Exception:  # noqa: BLE001
        own = []
    return own + extra_roots() + system_roots()


def validation_context(fetch: bool = True) -> ValidationContext:
    """Public roots + the signing chain + extra roots. Revocation is soft-fail so a
    certificate without OCSP/CRL endpoints (e.g. a private CA) can still be embedded."""
    return ValidationContext(trust_roots=trust_roots(), allow_fetching=fetch, revocation_mode="soft-fail")


# --------------------------------------------------------------------------- signing
def signature_metadata(**kwargs) -> tuple[signers.PdfSignatureMetadata, bool]:
    """PdfSignatureMetadata for the configured level. Returns (meta, lta)."""
    lta = level() == "LTA"
    if lta:
        kwargs.update(embed_validation_info=True, use_pades_lta=True, validation_context=validation_context())
    return signers.PdfSignatureMetadata(**kwargs), lta


def level_name(timestamped: bool, lta: bool) -> str:
    if timestamped and lta:
        return "PAdES-B-LTA"
    return "PAdES-B-T" if timestamped else "PAdES-B-B"


# --------------------------------------------------------------------------- inspection
def inspect(pdf: bytes) -> dict:
    """What a signed PDF contains: signatures, document timestamps, DSS, level."""
    info = {"signatures": 0, "documentTimestamps": [], "dss": False, "level": None, "renewBy": None}
    try:
        reader = PdfFileReader(io.BytesIO(pdf), strict=False)
        sigs = reader.embedded_signatures
    except Exception:  # noqa: BLE001
        return info
    info["dss"] = "/DSS" in reader.root
    for s in sigs:
        if s.sig_object_type == "/DocTimeStamp":
            entry = {"field": s.field_name}
            try:
                tst = s.signed_data["encap_content_info"]["content"].parsed
                entry["time"] = tst["gen_time"].native.isoformat()
                cert = _tsa_cert(s)
                if cert is not None:
                    entry["tsa"] = cert.subject.human_friendly
                    entry["tsaValidTo"] = cert["tbs_certificate"]["validity"]["not_after"].native.isoformat()
            except Exception:  # noqa: BLE001
                pass
            info["documentTimestamps"].append(entry)
        else:
            info["signatures"] += 1
    if info["documentTimestamps"] and info["dss"]:
        info["level"] = "PAdES-B-LTA"
        info["renewBy"] = info["documentTimestamps"][-1].get("tsaValidTo")
    elif sigs:
        info["level"] = "PAdES-B-T" if _has_sig_timestamp(sigs) else "PAdES-B-B"
    return info


def _tsa_cert(embedded):
    sd = embedded.signed_data
    sid = sd["signer_infos"][0]["sid"]
    for c in sd["certificates"]:
        cert = c.chosen
        if sid.name == "issuer_and_serial_number":
            if cert.serial_number == sid.chosen["serial_number"].native and cert.issuer == sid.chosen["issuer"]:
                return cert
        elif cert.key_identifier == sid.chosen.native:
            return cert
    return None


def _has_sig_timestamp(sigs) -> bool:
    for s in sigs:
        try:
            if s.signer_info["unsigned_attrs"].native and any(
                a["type"] == "signature_time_stamp_token" for a in s.signer_info["unsigned_attrs"].native
            ):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


# --------------------------------------------------------------------------- extension & renewal
def extend(pdf: bytes) -> bytes:
    """Bring a signed PDF to B-LTA, or add a fresh archive timestamp to one that already is.
    Raises RuntimeError when no TSA is configured."""
    ts = timestamper()
    if ts is None:
        raise RuntimeError("No timestamp authority is configured.")
    vc = validation_context()
    reader = PdfFileReader(io.BytesIO(pdf), strict=False)
    stamper = signers.PdfTimeStamper(ts)
    has_doc_ts = any(s.sig_object_type == "/DocTimeStamp" for s in reader.embedded_signatures)
    if has_doc_ts:
        return stamper.update_archival_timestamp_chain(reader, vc).getvalue()
    sigs = [s for s in reader.embedded_signatures if s.sig_object_type != "/DocTimeStamp"]
    if not sigs:
        raise RuntimeError("The PDF has no signature to extend.")
    out = add_validation_info(sigs[-1], vc, in_place=False)
    writer = IncrementalPdfFileWriter(out)
    return stamper.timestamp_pdf(writer, "sha256", validation_context=vc).getvalue()


def renew_document(doc) -> bool:
    """Extend one stored document; keeps the previous hash so old copies still verify."""
    from .. import audit, storage
    from ..security import sha256_hex

    if not doc.signed_key:
        return False
    old = storage.load(doc.signed_key)
    new = extend(old)
    old_key, old_hash = doc.signed_key, doc.signed_sha256
    doc.signed_key = storage.save(new, "signed")
    doc.signed_sha256 = sha256_hex(new)
    hashes = [h for h in (doc.archive_hashes or "").split(",") if h]
    if old_hash and old_hash not in hashes:
        hashes.append(old_hash)
    doc.archive_hashes = ",".join(hashes)[-4000:]
    meta = inspect(new)
    doc.ltv_level = meta["level"]
    doc.ltv_renew_by = _parse(meta.get("renewBy"))
    audit.record("document.ltv_extended", object_type="document", object_id=doc.public_id,
                 details={"previousSha256": old_hash, "sha256": doc.signed_sha256, "level": doc.ltv_level})
    db.session.commit()
    try:
        storage.delete(old_key)
    except Exception:  # noqa: BLE001
        pass
    return True


def record_level(doc, pdf: bytes) -> None:
    meta = inspect(pdf)
    doc.ltv_level = meta["level"]
    doc.ltv_renew_by = _parse(meta.get("renewBy"))


def _parse(value):
    from datetime import datetime

    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def renew_due(limit: int = 20, *, upgrade: bool = False) -> int:
    """Renew archive timestamps that expire within RENEW_DAYS; with upgrade=True also bring
    older B-B / B-T documents to B-LTA. Returns the number of documents extended."""
    from ..models import Document

    if timestamper() is None:
        return 0
    days = int(current_app.config.get("LTV_RENEW_DAYS", 365))
    q = db.session.query(Document).filter(Document.signed_key.isnot(None))
    due = q.filter(Document.ltv_renew_by.isnot(None), Document.ltv_renew_by <= utcnow() + timedelta(days=days))
    docs = due.limit(limit).all()
    if upgrade and len(docs) < limit:
        docs += q.filter((Document.ltv_level.is_(None)) | (Document.ltv_level != "PAdES-B-LTA")) \
                 .order_by(Document.id).limit(limit - len(docs)).all()
    done = 0
    for d in docs:
        try:
            if renew_document(d):
                done += 1
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            current_app.logger.warning("LTV extension failed for %s: %s", d.public_id, exc)
            from . import alerts

            alerts.raise_alert(f"ltv_failed:{d.public_id}", "warning",
                               f"Could not extend long-term validation of document {d.public_id}: {exc}"[:500],
                               kind="ltv_failed", client_id=d.client_id)
    return done


def test_timestamp() -> tuple[bool, str]:
    """Ask the TSA for a timestamp on a test value."""
    import asyncio
    import hashlib

    ts = timestamper()
    if ts is None:
        return False, "No timestamp authority is set."
    try:
        token = asyncio.run(ts.async_timestamp(hashlib.sha256(b"catics-sign test").digest(), "sha256"))
        tst = token["content"]["encap_content_info"]["content"].parsed
        return True, tst["gen_time"].native.isoformat()
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:300]


def stats() -> dict:
    from sqlalchemy import func

    from ..models import Document

    rows = db.session.query(Document.ltv_level, func.count(Document.id)).filter(
        Document.signed_key.isnot(None)).group_by(Document.ltv_level).all()
    out = {k or "unknown": v for k, v in rows}
    soon = db.session.query(func.count(Document.id)).filter(
        Document.ltv_renew_by.isnot(None),
        Document.ltv_renew_by <= utcnow() + timedelta(days=int(current_app.config.get("LTV_RENEW_DAYS", 365)))).scalar()
    out["renewSoon"] = soon or 0
    return out

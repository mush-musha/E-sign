"""Signature validation of uploaded PDFs (FR-VER-02)."""
from __future__ import annotations

import io

from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign.validation import validate_pdf_signature, validate_pdf_timestamp
from pyhanko_certvalidator import ValidationContext
from sqlalchemy import or_

from ..extensions import db
from ..models import Document
from ..security import sha256_hex
from . import pki


def validate(data: bytes) -> dict:
    result = {
        "sha256": sha256_hex(data),
        "knownDocument": None,
        "signatures": [],
        "valid": False,
        "intact": False,
    }
    doc = db.session.query(Document).filter(or_(
        Document.signed_sha256 == result["sha256"],
        Document.archive_hashes.contains(result["sha256"]))).first()
    if doc is not None:
        result["knownDocument"] = {
            "documentId": doc.public_id,
            "signatory": mask_name(doc.signatory.full_name),
            "signedAt": doc.signed_at.isoformat() if doc.signed_at else None,
        }
    try:
        reader = PdfFileReader(io.BytesIO(data), strict=False)
        sigs = reader.embedded_signatures
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"Unreadable PDF: {type(exc).__name__}"
        return result
    if not sigs:
        result["error"] = "The PDF contains no digital signature."
        return result

    from . import ltv

    def _vc():
        try:
            return ValidationContext(trust_roots=ltv.trust_roots(), allow_fetching=False)
        except Exception:  # noqa: BLE001
            return ValidationContext(allow_fetching=False)

    vc = _vc()
    info = ltv.inspect(data)
    result["level"] = info["level"]
    result["documentTimestamps"] = []
    all_ok = True
    for sig in sigs:
        if sig.sig_object_type == "/DocTimeStamp":
            try:
                ts = validate_pdf_timestamp(sig, validation_context=_vc())
                result["documentTimestamps"].append({
                    "field": sig.field_name, "time": ts.timestamp.isoformat() if ts.timestamp else None,
                    "tsa": ts.signing_cert.subject.human_friendly, "intact": bool(ts.intact),
                    "valid": bool(ts.valid), "trusted": bool(ts.trusted)})
                all_ok = all_ok and bool(ts.intact and ts.valid)
            except Exception as exc:  # noqa: BLE001
                result["documentTimestamps"].append({"field": sig.field_name, "error": f"{type(exc).__name__}"})
                all_ok = False
            continue
        try:
            status = validate_pdf_signature(sig, vc)
            entry = {
                "field": sig.field_name,
                "signer": status.signing_cert.subject.human_friendly,
                "serialNumber": format(status.signing_cert.serial_number, "X"),
                "signingTime": status.signer_reported_dt.isoformat() if status.signer_reported_dt else None,
                "intact": bool(status.intact),
                "cryptoValid": bool(status.valid),
                "trusted": bool(status.trusted),
                "coverage": status.coverage.name if status.coverage else None,
                "modificationLevel": status.modification_level.name if status.modification_level else None,
                "timestamped": status.timestamp_validity is not None,
                "summary": status.summary(),
            }
            # After the signature, only validation data and archive timestamps may be added (B-LTA).
            ok = entry["intact"] and entry["cryptoValid"] and (
                entry["coverage"] == "ENTIRE_FILE"
                or (entry["modificationLevel"] in ("NONE", "LTA_UPDATES") and bool(status.docmdp_ok is not False)))
        except Exception as exc:  # noqa: BLE001
            entry = {"field": sig.field_name, "error": f"{type(exc).__name__}: {exc}"[:300]}
            ok = False
        all_ok = all_ok and ok
        result["signatures"].append(entry)
    result["intact"] = all(s.get("intact") for s in result["signatures"]) and bool(result["signatures"])
    result["valid"] = all_ok
    return result


def mask_name(name: str) -> str:
    """'Awa Koné Traoré' -> 'Awa K. T.' (NFR-DATA-03)."""
    parts = name.split()
    if len(parts) <= 1:
        return name
    return " ".join([parts[0]] + [p[0] + "." for p in parts[1:]])

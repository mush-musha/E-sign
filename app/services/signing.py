"""Signature workflow: request validation, document creation, OTP consent,
PAdES signing, sealing and hand-off to deposit (URS 6.1–6.3)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import secrets
from datetime import timedelta

from flask import current_app
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.sign import signers
from pyhanko.sign.fields import MDPPerm, SigSeedSubFilter
from sqlalchemy.exc import IntegrityError

from .. import audit, storage
from ..errors import ApiError, api_error
from ..extensions import db
from ..models import (
    CHANNELS,
    Client,
    DepositTarget,
    Document,
    DocumentStatus,
    SignatureEvent,
    Signatory,
    Template,
    _aware,
    utcnow,
)
from ..security import encrypt_bytes, sha256_hex
from . import deposit, jobs, pdf_tools, pki, webhooks
from . import urls


# --------------------------------------------------------------------------- validation
def _req(payload: dict, key: str, field: str | None = None, max_len: int = 200) -> str:
    value = payload.get(key)
    if value is None or str(value).strip() == "":
        raise api_error("VALIDATION_ERROR", f"'{field or key}' is required.", field or key)
    value = str(value).strip()
    if len(value) > max_len:
        raise api_error("VALIDATION_ERROR", f"'{field or key}' is longer than {max_len} characters.", field or key)
    return value


def _obj(payload: dict, key: str) -> dict:
    value = payload.get(key) or {}
    if not isinstance(value, dict):
        raise api_error("VALIDATION_ERROR", f"'{key}' must be an object.", key)
    return value


def normalize_request(payload: dict, client: Client) -> dict:
    if not isinstance(payload, dict):
        raise api_error("VALIDATION_ERROR", "Request body must be a JSON object.")
    sig = _obj(payload, "signatory")
    if not sig:
        raise api_error("VALIDATION_ERROR", "'signatory' is required.", "signatory")
    channel = _req(payload, "channel").lower()
    if channel not in CHANNELS:
        raise api_error("VALIDATION_ERROR", f"'channel' must be one of {', '.join(CHANNELS)}.", "channel")

    consent = _obj(payload, "consent")
    mode = (consent.get("mode") or "none").lower()
    if mode not in ("none", "otp"):
        raise api_error("VALIDATION_ERROR", "'consent.mode' must be none or otp.", "consent.mode")
    if mode == "otp" and not (sig.get("phone") or sig.get("email")):
        raise api_error("VALIDATION_ERROR", "OTP consent needs the signatory's phone or email.", "signatory.phone")

    callback = payload.get("callbackUrl")
    if callback and not str(callback).startswith(("https://", "http://")):
        raise api_error("VALIDATION_ERROR", "'callbackUrl' must be an http(s) URL.", "callbackUrl")

    dep = payload.get("deposit", "default")
    target_id = None
    if dep in (None, False, "none"):
        target_id = None
    elif dep == "default" or dep is True:
        default = (
            db.session.query(DepositTarget)
            .filter_by(client_id=client.id, is_default=True, active=True)
            .first()
        )
        target_id = default.id if default else None
    elif isinstance(dep, dict) and dep.get("targetId") is not None:
        target = db.session.get(DepositTarget, int(dep["targetId"]))
        if target is None or target.client_id != client.id or not target.active:
            raise api_error("DEPOSIT_TARGET_NOT_FOUND", field="deposit.targetId")
        target_id = target.id
    else:
        raise api_error("VALIDATION_ERROR", "'deposit' must be 'default', false, or {targetId}.", "deposit")

    return {
        "externalReference": _req(payload, "externalReference", max_len=120),
        "title": (payload.get("title") or "")[:255] or None,
        "channel": channel,
        "signatory": {
            "signatoryId": _req(sig, "signatoryId", "signatory.signatoryId", 100),
            "fullName": _req(sig, "fullName", "signatory.fullName", 200),
            "idNumber": (sig.get("idNumber") or None),
            "phone": (sig.get("phone") or None),
            "email": (sig.get("email") or None),
            "segment": (str(sig["segment"]).upper()[:50] if sig.get("segment") else None),
        },
        "signatureAppearance": _obj(payload, "signatureAppearance"),
        "initials": _obj(payload, "initials"),
        "qrCode": _obj(payload, "qrCode"),
        "timestamp": bool(payload.get("timestamp", True)),
        "language": payload.get("language") if payload.get("language") in ("en", "fr") else None,
        "consent": {"mode": mode, "ip": consent.get("ip"), "userAgent": consent.get("userAgent"),
                    "acceptedAt": consent.get("acceptedAt")},
        "callbackUrl": callback or None,
        "depositTargetId": target_id,
    }


def decode_base64_pdf(value: str | None) -> bytes:
    if not value:
        raise api_error("VALIDATION_ERROR", "'document' (Base64 PDF) is required.", "document")
    try:
        return base64.b64decode(value.split(",", 1)[-1], validate=False)
    except (ValueError, TypeError) as exc:
        raise api_error("INVALID_PDF", "'document' is not valid Base64.", "document") from exc


def find_template(client: Client, template_ref) -> Template:
    q = db.session.query(Template).filter(Template.active.is_(True))
    q = q.filter((Template.client_id == client.id) | (Template.client_id.is_(None)))
    tpl = None
    if isinstance(template_ref, int) or (isinstance(template_ref, str) and template_ref.isdigit()):
        tpl = q.filter(Template.id == int(template_ref)).first()
    if tpl is None and template_ref:
        tpl = q.filter(Template.code == str(template_ref)).order_by(Template.version.desc()).first()
    if tpl is None:
        raise api_error("TEMPLATE_NOT_FOUND", field="templateId")
    return tpl


# --------------------------------------------------------------------------- creation
def _fingerprint(normalized: dict, pdf_hash: str) -> str:
    body = json.dumps({k: v for k, v in normalized.items() if k != "consent"}, sort_keys=True, default=str)
    return hashlib.sha256((body + pdf_hash).encode()).hexdigest()


def _upsert_signatory(client: Client, data: dict) -> Signatory:
    s = db.session.query(Signatory).filter_by(client_id=client.id, external_id=data["signatoryId"]).one_or_none()
    if s is None:
        s = Signatory(client_id=client.id, external_id=data["signatoryId"], full_name=data["fullName"])
        db.session.add(s)
    s.full_name = data["fullName"]
    for attr, key in (("id_number", "idNumber"), ("phone", "phone"), ("email", "email"), ("segment", "segment")):
        if data.get(key):
            setattr(s, attr, data[key])
    db.session.flush()
    return s


def create_and_sign(
    client: Client,
    normalized: dict,
    pdf_bytes: bytes,
    idempotency_key: str,
    *,
    template: Template | None = None,
    request_ip: str | None = None,
) -> tuple[Document, bool, str | None]:
    """Create a document and sign it (or wait for OTP).

    Returns (document, replayed, debug_otp).
    """
    cfg = current_app.config
    if not idempotency_key or len(idempotency_key) > 120:
        raise api_error("VALIDATION_ERROR", "Header 'Idempotency-Key' is required (max 120 chars).", "Idempotency-Key")

    pdf_hash = sha256_hex(pdf_bytes)
    fingerprint = _fingerprint(normalized, pdf_hash)

    existing = db.session.query(Document).filter_by(client_id=client.id, idempotency_key=idempotency_key).one_or_none()
    if existing is not None:
        if existing.options.get("fingerprint") != fingerprint:
            raise api_error("DUPLICATE_REQUEST")
        return existing, True, None

    pdf_bytes = pdf_tools.strip_content_credentials(pdf_bytes)
    info = pdf_tools.validate_pdf(pdf_bytes, cfg["MAX_UPLOAD_MB"])
    signatory = _upsert_signatory(client, normalized["signatory"])
    options = {
        "fingerprint": fingerprint,
        "signatureAppearance": {**(template.defaults.get("signatureAppearance", {}) if template else {}),
                                **normalized["signatureAppearance"]},
        "initials": {**(template.defaults.get("initials", {}) if template else {}), **normalized["initials"]},
        "qrCode": {**(template.defaults.get("qrCode", {}) if template else {}), **normalized["qrCode"]},
        "timestamp": normalized["timestamp"],
        "consent": {k: v for k, v in normalized["consent"].items() if v},
    }
    if normalized.get("language"):
        options["pdf_language"] = normalized["language"]
    if request_ip and "ip" not in options["consent"]:
        options["consent"]["ip"] = request_ip

    doc = Document(
        client_id=client.id,
        signatory_id=signatory.id,
        template_id=template.id if template else None,
        deposit_target_id=normalized["depositTargetId"],
        external_reference=normalized["externalReference"],
        idempotency_key=idempotency_key,
        channel=normalized["channel"],
        title=normalized["title"] or (template.name if template else None),
        status=DocumentStatus.RECEIVED,
        options=options,
        original_key=storage.save(pdf_bytes, "original"),
        original_sha256=sha256_hex(pdf_bytes),
        size_bytes=len(pdf_bytes),
        page_count=info.page_count,
        verify_token=secrets.token_urlsafe(24),
        callback_url=normalized["callbackUrl"],
    )
    db.session.add(doc)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        storage.delete(doc.original_key)
        existing = db.session.query(Document).filter_by(client_id=client.id, idempotency_key=idempotency_key).one()
        return existing, True, None

    audit.record("document.received", object_type="document", object_id=doc.public_id,
                 details={"externalReference": doc.external_reference, "channel": doc.channel,
                          "sha256": sha256_hex(pdf_bytes), "template": template.code if template else None})
    debug_otp = None
    if normalized["consent"]["mode"] == "otp":
        debug_otp = _issue_otp(doc)
        db.session.commit()
        return doc, False, debug_otp

    db.session.commit()
    sign_document(doc)
    return doc, False, None


# --------------------------------------------------------------------------- OTP consent
def _otp_hash(doc: Document, code: str) -> str:
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"{doc.public_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _issue_otp(doc: Document) -> str | None:
    """Create a code and deliver it to the signatory: by SMS when they have a mobile number and SMS
    is set up, otherwise by e-mail. Raises when codes are requested too often (auth_guard)."""
    from . import auth_guard, mailer, sms

    guard = (doc.options or {}).get("otp_guard")
    wait = auth_guard.send_wait(guard)
    if wait:
        raise api_error("RATE_LIMITED", f"Too many codes requested; try again in {auth_guard.wait_text(wait)}.",
                        "otp")
    code = f"{secrets.randbelow(10**6):06d}"
    ttl = current_app.config["OTP_TTL_SECONDS"]
    expires = utcnow() + timedelta(seconds=ttl)
    opts = dict(doc.options)
    opts["otp"] = {"hash": _otp_hash(doc, code), "expiresAt": expires.isoformat(), "attempts": 0}
    opts["otp_guard"] = auth_guard.record_send(guard)
    doc.options = opts
    doc.status = DocumentStatus.AWAITING
    sig = doc.signatory
    minutes = max(1, ttl // 60)
    title = doc.title or doc.external_reference or "your document"
    channel = None
    if sig.phone and sms.available():
        if sms.send(to=sig.phone, kind="otp", client=doc.client, document_id=doc.id,
                    body=f"{doc.client.name}: your signing code for {title} is {code}. Valid {minutes} min. "
                         "Do not share it.") is not None:
            channel = "sms"
    if channel is None and sig.email:
        mailer.send(to_email=sig.email, to_name=sig.full_name, client=doc.client, document_id=doc.id, kind="otp",
                    subject=f"Your code for {title}", template="otp", title=title, code=code, minutes=minutes)
        channel = "email"
    current_app.logger.info("OTP for document %s issued by %s", doc.public_id, channel or "nothing (no contact)")
    audit.record("document.otp_issued", object_type="document", object_id=doc.public_id,
                 details={"channel": channel})
    return code if current_app.config["OTP_DEBUG"] else None


def resend_otp(doc: Document) -> str | None:
    if doc.status != DocumentStatus.AWAITING:
        raise api_error("VALIDATION_ERROR", "Document is not awaiting signature.", "status")
    code = _issue_otp(doc)
    db.session.commit()
    return code


def confirm_otp(doc: Document, code: str, ip: str | None = None, user_agent: str | None = None) -> Document:
    if doc.status != DocumentStatus.AWAITING:
        raise api_error("VALIDATION_ERROR", "Document is not awaiting signature.", "status")
    otp = dict(doc.options.get("otp") or {})
    if not otp:
        raise api_error("VALIDATION_ERROR", "No OTP was issued for this document.", "otp")
    from datetime import datetime

    from . import auth_guard

    guard = (doc.options or {}).get("otp_guard")
    if auth_guard.locked_for(guard):
        raise api_error("RATE_LIMITED", "Too many wrong codes; try again in "
                        f"{auth_guard.wait_text(auth_guard.locked_for(guard))}.", "otp")
    if utcnow() > _aware(datetime.fromisoformat(otp["expiresAt"])):
        raise api_error("VALIDATION_ERROR", "The OTP has expired; request a new one.", "otp")
    if otp["attempts"] >= current_app.config["OTP_MAX_ATTEMPTS"]:
        raise api_error("VALIDATION_ERROR", "Too many wrong attempts; request a new OTP.", "otp")
    if not hmac.compare_digest(otp["hash"], _otp_hash(doc, str(code or "").strip())):
        otp["attempts"] += 1
        guard, _locked = auth_guard.record_result(guard, False)
        doc.options = {**doc.options, "otp": otp, "otp_guard": guard}
        audit.record("document.otp_failed", object_type="document", object_id=doc.public_id, result="failure")
        db.session.commit()
        raise api_error("VALIDATION_ERROR", "The OTP is incorrect.", "otp")
    consent = dict(doc.options.get("consent") or {})
    consent.update({"mode": "otp", "otpVerifiedAt": utcnow().isoformat()})
    if ip:
        consent["ip"] = ip
    if user_agent:
        consent["userAgent"] = user_agent[:300]
    opts = {k: v for k, v in doc.options.items() if k != "otp"}
    opts["consent"] = consent
    doc.options = opts
    db.session.commit()
    sign_document(doc)
    return doc


# --------------------------------------------------------------------------- signing
def seal_pdf(pdf: bytes, *, reason: str, location: str | None, name: str, timestamp: bool = True) -> tuple[bytes, str]:
    """Certify the PDF with the platform certificate (no further changes allowed), timestamp it
    and, at the B-LTA level, embed validation data plus a document timestamp.
    Returns (signed bytes, PAdES level)."""
    from . import ltv

    want = ltv.level()
    timestamper = ltv.timestamper() if timestamp and want != "B" else None
    if timestamp and timestamper is None and current_app.config["REQUIRE_TIMESTAMP"]:
        raise api_error("TIMESTAMP_FAILED", "Timestamp required but no timestamp authority is configured.")
    base = dict(field_name="CATICS_SIGN", md_algorithm="sha256", subfilter=SigSeedSubFilter.PADES, certify=True,
                docmdp_permissions=MDPPerm.NO_CHANGES, reason=reason, location=location, name=name)

    def _sign(meta):
        return signers.sign_pdf(IncrementalPdfFileWriter(io.BytesIO(pdf)), meta, signer=pki.get_signer(),
                                timestamper=timestamper).getvalue()

    lta = False
    try:
        if timestamper is not None:
            meta, lta = ltv.signature_metadata(**base)
        else:
            meta = signers.PdfSignatureMetadata(**base)
        try:
            out = _sign(meta)
        except Exception as exc:  # noqa: BLE001
            if not lta or "timestamp" in f"{type(exc).__name__} {exc}".lower():
                raise
            # Validation data could not be collected (e.g. OCSP unreachable): keep B-T and warn.
            current_app.logger.warning("LTV embedding failed, signing at B-T: %s", exc)
            from . import alerts

            alerts.raise_alert("ltv_embed_failed", "warning",
                               f"Long-term validation data could not be embedded ({type(exc).__name__}); "
                               "documents are signed at PAdES B-T until this is fixed.", kind="ltv_failed")
            lta = False
            out = _sign(signers.PdfSignatureMetadata(**base))
    except Exception as exc:  # noqa: BLE001
        if timestamper is not None and "timestamp" in f"{type(exc).__name__} {exc}".lower():
            raise api_error("TIMESTAMP_FAILED") from exc
        raise
    return out, ltv.level_name(timestamper is not None, lta)


def _timestamper():
    from . import ltv

    return ltv.timestamper()


def sign_document(doc: Document) -> Document:
    """Apply overlays, seal and sign with the current certificate."""
    doc.status = DocumentStatus.PROCESSING
    db.session.commit()
    try:
        cert = pki.reserve_signature(doc.client_id)
    except ApiError as err:
        _fail(doc, err)
        raise

    try:
        signed_at = utcnow()
        sig = doc.signatory
        opts = doc.options
        appearance = opts.get("signatureAppearance", {})
        verify_url = f"{urls.base_url()}/v/{doc.verify_token}"
        from .pdf_text import document_language, t

        pdf_lang = document_language(doc)
        pdf, flattened = pdf_tools.flatten_signatures(storage.load(doc.original_key))
        if flattened:
            audit.record("document.existing_signatures_flattened", object_type="document", object_id=doc.public_id,
                         details={"count": flattened})
        pdf = pdf_tools.apply_overlays(
            pdf,
            signer_name=sig.full_name,
            signed_at=signed_at,
            document_id=doc.public_id,
            verify_url=verify_url,
            appearance=appearance,
            initials=opts.get("initials", {}),
            qr=opts.get("qrCode", {}),
            lang=pdf_lang,
        )
        # Sealed document: signatory data is embedded encrypted (FR-SIG-10).
        sealed_data = json.dumps({
            "documentId": doc.public_id, "signatoryId": sig.external_id, "fullName": sig.full_name,
            "idNumber": sig.id_number, "phone": sig.phone, "email": sig.email,
            "signedAt": signed_at.isoformat(), "consent": opts.get("consent", {}),
        }).encode()
        pdf = pdf_tools.embed_metadata(pdf, {
            "/CaticsDocumentId": doc.public_id,
            "/CaticsSignatoryData": encrypt_bytes(sealed_data).decode(),
            "/CaticsVerifyUrl": verify_url,
        })

        signed, level = seal_pdf(pdf, reason=appearance.get("reason") or t("Electronic signature", pdf_lang),
                                 location=appearance.get("location"), name=sig.full_name,
                                 timestamp=opts.get("timestamp", True))
        timestamper = level != "PAdES-B-B" or None
        signed_hash = sha256_hex(signed)
        from . import ltv

        ltv.record_level(doc, signed)

        doc.signed_key = storage.save(signed, "signed")
        doc.signed_sha256 = signed_hash
        doc.signed_at = signed_at
        doc.certificate_id = cert.id
        doc.timestamped = timestamper is not None
        doc.status = DocumentStatus.SIGNED
        doc.first_viewed_at = doc.first_viewed_at or signed_at
        doc.completed_at = signed_at
        doc.error_code = doc.error_message = None
        db.session.add(SignatureEvent(
            document_id=doc.id, signatory_id=sig.id, certificate_serial=cert.serial_number,
            original_sha256=doc.original_sha256, signed_sha256=signed_hash,
            signature_level=level,
            timestamp_info={"tsa": ltv.tsa_url()} if timestamper else None,
            consent=opts.get("consent", {}), signed_at=signed_at,
        ))
        pki.record_signed(cert.id)
        audit.record("document.signed", object_type="document", object_id=doc.public_id,
                     details={"certificate": cert.serial_number, "sha256": signed_hash,
                              "level": level})
        db.session.commit()
    except ApiError as err:
        db.session.rollback()
        pki.release_signature(cert.id, doc.client_id)
        _fail(doc, err)
        raise
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.exception("signing failed for %s", doc.public_id)
        pki.release_signature(cert.id, doc.client_id)
        err = api_error("SIGNING_FAILED", f"Signing failed: {type(exc).__name__}")
        _fail(doc, err)
        raise err from exc

    db.session.refresh(cert)
    pki.check_alerts(cert)
    jobs.submit(webhooks.send, doc.id, "document.signed")
    if doc.deposit_target_id:
        deposit.schedule(doc.id)
    return doc


def _fail(doc: Document, err: ApiError) -> None:
    doc = db.session.merge(doc)
    doc.status = DocumentStatus.FAILED
    doc.error_code = err.code
    doc.error_message = err.message
    audit.record("document.sign", object_type="document", object_id=doc.public_id, result="failure",
                 details={"error": err.code})
    db.session.commit()
    jobs.submit(webhooks.send, doc.id, "document.failed")

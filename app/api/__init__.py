"""REST API v1 – URS section 7."""
from __future__ import annotations

import base64
import hmac
import json
from datetime import date, datetime
from functools import wraps

from flask import Blueprint, Response, current_app, g, jsonify, request

from .. import audit, storage
from ..errors import ApiError, api_error
from ..extensions import db
from ..models import Client, Document, DocumentStatus, Signatory, Template
from ..security import hash_secret, issue_access_token, read_access_token
from ..services import deposit, pki, signing, stats, verification
from ..services.pdf_tools import fill_template
from ..services import urls

bp = Blueprint("api", __name__)


# --------------------------------------------------------------------------- helpers
def ok(data, status: int = 200, **extra):
    body = {"status": "ok", "data": data}
    body.update(extra)
    return jsonify(body), status


def client_ip() -> str | None:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip() or None


def _api_key_client(token: str) -> int | None:
    """`csk_<prefix>_<secret>` API keys created in the console (Settings → API keys)."""
    from ..models import ApiKey, utcnow

    parts = token.split("_", 2)
    if len(parts) != 3:
        return None
    key = db.session.query(ApiKey).filter_by(prefix=parts[1]).one_or_none()
    if key is None or not key.is_valid or not hmac.compare_digest(key.secret_hash, hash_secret(parts[2])):
        return None
    now = utcnow()
    if key.last_used_at is None or (now - (key.last_used_at if key.last_used_at.tzinfo else
                                           key.last_used_at.replace(tzinfo=now.tzinfo))).total_seconds() > 60:
        key.last_used_at = now
        db.session.commit()
    return key.client_id


def require_client(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else None
        if token and token.startswith("csk_"):
            client_id = _api_key_client(token)
        else:
            client_id = read_access_token(token) if token else None
        client = db.session.get(Client, client_id) if client_id else None
        if client is None:
            raise api_error("UNAUTHORIZED")
        if not client.is_operational:
            raise api_error("FORBIDDEN", "This organisation is not active (pending approval or suspended).")
        from ..services import ratelimit

        ratelimit.check_api_client(client.id)
        request.api_client = client
        g.client = client
        return fn(*args, **kwargs)

    return wrapper


def json_body() -> dict:
    data = request.get_json(silent=True)
    if data is None:
        raise api_error("VALIDATION_ERROR", "Body must be valid JSON (Content-Type: application/json).")
    return data


def own_document(public_id: str) -> Document:
    doc = db.session.query(Document).filter_by(public_id=public_id).one_or_none()
    if doc is None:
        raise api_error("NOT_FOUND", "Document not found.")
    if doc.client_id != g.client.id:  # FR-RET-04
        raise api_error("FORBIDDEN")
    return doc


def iso(dt):
    return dt.isoformat() if dt else None


def document_json(doc: Document, *, debug_otp: str | None = None) -> dict:
    base = urls.base_url()
    data = {
        "documentId": doc.public_id,
        "externalReference": doc.external_reference,
        "title": doc.title,
        "status": doc.status,
        "channel": doc.channel,
        "signatoryId": doc.signatory.external_id,
        "template": doc.template.code if doc.template else None,
        "pageCount": doc.page_count,
        "createdAt": iso(doc.created_at),
        "signedAt": iso(doc.signed_at),
        "depositedAt": iso(doc.deposited_at),
        "timestamped": doc.timestamped,
        "originalSha256": doc.original_sha256,
        "signedSha256": doc.signed_sha256,
        "certificateSerial": doc.certificate.serial_number if doc.certificate else None,
        "verifyUrl": f"{base}/v/{doc.verify_token}",
        "downloadUrl": f"{base}/api/v1/documents/{doc.public_id}" if doc.signed_key else None,
        "error": {"code": doc.error_code, "message": doc.error_message} if doc.error_code else None,
    }
    if doc.deposit_target:
        last = doc.deposit_logs[0] if doc.deposit_logs else None
        data["deposit"] = {"target": doc.deposit_target.name, "kind": doc.deposit_target.kind,
                           "lastAttempt": {"status": last.status, "file": last.remote_file, "at": iso(last.created_at),
                                           "message": last.message} if last else None}
    if debug_otp:
        data["debugOtp"] = debug_otp
    return data


def parse_date(name: str) -> date | None:
    value = request.args.get(name)
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise api_error("VALIDATION_ERROR", f"'{name}' must be YYYY-MM-DD.", name) from exc


def stats_filters() -> stats.Filters:
    tpl = request.args.get("templateId")
    return stats.Filters(start=parse_date("from"), end=parse_date("to"), client_id=g.client.id,
                         channel=request.args.get("channel"), template_id=int(tpl) if tpl and tpl.isdigit() else None)


# --------------------------------------------------------------------------- health & auth
@bp.get("/openapi.yaml")
def openapi():
    return current_app.send_static_file("openapi.yaml")


@bp.get("/health")
def health():
    try:
        pki.ping_db()
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False
    cert = None
    try:
        c = pki.current_certificate()
        cert = c.validity_status if c else "missing"
    except Exception:  # noqa: BLE001
        cert = "unknown"
    status = 200 if db_ok else 503
    return jsonify({"status": "ok" if db_ok else "degraded", "database": db_ok, "certificate": cert}), status


@bp.post("/auth/token")
def token():
    data = request.get_json(silent=True) or request.form.to_dict()
    cid, secret = data.get("client_id"), data.get("client_secret")
    if request.authorization and request.authorization.type == "basic":
        cid, secret = request.authorization.username, request.authorization.password
    if data.get("grant_type", "client_credentials") != "client_credentials":
        raise api_error("VALIDATION_ERROR", "grant_type must be client_credentials.", "grant_type")
    client = db.session.query(Client).filter_by(client_key=cid or "").one_or_none()
    if client is None or not client.is_operational or not hmac.compare_digest(client.secret_hash, hash_secret(secret or "")):
        audit.record("auth.token", result="failure", actor_type="client", actor_label=str(cid)[:60], commit=True)
        raise api_error("UNAUTHORIZED", "Invalid client credentials.")
    audit.record("auth.token", actor_type="client", actor_id=client.id, actor_label=client.code, commit=True)
    return jsonify({"access_token": issue_access_token(client.id), "token_type": "Bearer",
                    "expires_in": current_app.config["TOKEN_TTL_SECONDS"]})


# --------------------------------------------------------------------------- signing
def _payload_and_pdf() -> tuple[dict, bytes]:
    if request.mimetype == "multipart/form-data":
        file = request.files.get("document")
        if file is None:
            raise api_error("VALIDATION_ERROR", "Multipart field 'document' (PDF file) is required.", "document")
        try:
            payload = json.loads(request.form.get("payload") or "{}")
        except json.JSONDecodeError as exc:
            raise api_error("VALIDATION_ERROR", "Field 'payload' must be JSON.", "payload") from exc
        return payload, file.read()
    payload = json_body()
    return payload, signing.decode_base64_pdf(payload.get("document"))


def _sign_one(payload: dict, pdf: bytes, key: str, template: Template | None = None):
    normalized = signing.normalize_request(payload, g.client)
    doc, replayed, debug_otp = signing.create_and_sign(g.client, normalized, pdf, key, template=template,
                                                      request_ip=client_ip())
    db.session.refresh(doc)
    code = 200 if replayed else (202 if doc.status == DocumentStatus.AWAITING else 201)
    return doc, code, debug_otp, replayed


@bp.post("/documents/sign")
@require_client
def sign():
    payload, pdf = _payload_and_pdf()
    doc, code, otp, replayed = _sign_one(payload, pdf, request.headers.get("Idempotency-Key", ""))
    return ok(document_json(doc, debug_otp=otp), code, replayed=replayed)


@bp.post("/documents/sign-from-template")
@require_client
def sign_from_template():
    payload = json_body()
    template = signing.find_template(g.client, payload.get("templateId") or payload.get("templateCode"))
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise api_error("VALIDATION_ERROR", "'data' must be an object of field values.", "data")
    missing = [f for f in template.fields if f not in data]
    if payload.get("strictFields") and missing:
        raise api_error("VALIDATION_ERROR", f"Missing template fields: {', '.join(missing)}", "data")
    pdf = fill_template(storage.load(template.storage_key), data)
    doc, code, otp, replayed = _sign_one(payload, pdf, request.headers.get("Idempotency-Key", ""), template)
    return ok(document_json(doc, debug_otp=otp), code, replayed=replayed)


@bp.post("/documents/sign/batch")
@require_client
def sign_batch():
    body = json_body()
    items = body.get("documents")
    if not isinstance(items, list) or not items:
        raise api_error("VALIDATION_ERROR", "'documents' must be a non-empty list.", "documents")
    if len(items) > current_app.config["MAX_BATCH"]:
        raise api_error("BATCH_TOO_LARGE", f"At most {current_app.config['MAX_BATCH']} documents per batch.")
    results = []
    for i, item in enumerate(items):
        try:
            if not isinstance(item, dict):
                raise api_error("VALIDATION_ERROR", "Each item must be an object.")
            key = item.get("idempotencyKey") or ""
            if item.get("templateId") or item.get("templateCode"):
                tpl = signing.find_template(g.client, item.get("templateId") or item.get("templateCode"))
                pdf = fill_template(storage.load(tpl.storage_key), item.get("data") or {})
            else:
                tpl, pdf = None, signing.decode_base64_pdf(item.get("document"))
            doc, code, otp, replayed = _sign_one(item, pdf, key, tpl)
            results.append({"index": i, "httpStatus": code, "replayed": replayed, **document_json(doc, debug_otp=otp)})
        except ApiError as err:
            db.session.rollback()
            results.append({"index": i, "httpStatus": err.http_status, **err.to_dict()["error"], "status": "error"})
    succeeded = sum(1 for r in results if r["httpStatus"] < 300)
    return ok({"total": len(results), "succeeded": succeeded, "failed": len(results) - succeeded, "results": results},
              207 if succeeded != len(results) else 200)


@bp.post("/documents/<public_id>/confirm")
@require_client
def confirm(public_id):
    doc = own_document(public_id)
    body = json_body()
    signing.confirm_otp(doc, body.get("otp"), ip=body.get("ip") or client_ip(), user_agent=body.get("userAgent"))
    db.session.refresh(doc)
    return ok(document_json(doc))


@bp.post("/documents/<public_id>/otp")
@require_client
def resend_otp(public_id):
    doc = own_document(public_id)
    code = signing.resend_otp(doc)
    return ok(document_json(doc, debug_otp=code))


# --------------------------------------------------------------------------- retrieval
@bp.get("/documents/<public_id>")
@require_client
def download(public_id):
    doc = own_document(public_id)
    if not doc.signed_key:
        raise api_error("NOT_FOUND", f"Document is not signed (status: {doc.status}).")
    data = storage.load(doc.signed_key)
    audit.record("document.downloaded", object_type="document", object_id=doc.public_id, commit=True)
    if request.args.get("format") == "base64":
        return ok({"documentId": doc.public_id, "fileName": f"{doc.external_reference}.pdf",
                   "contentBase64": base64.b64encode(data).decode(), "sha256": doc.signed_sha256})
    return Response(data, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{doc.external_reference}_{doc.public_id[:8]}.pdf"',
        "X-Content-SHA256": doc.signed_sha256 or "",
    })


@bp.get("/documents/<public_id>/status")
@require_client
def status(public_id):
    return ok(document_json(own_document(public_id)))


@bp.get("/documents/<public_id>/evidence")
@require_client
def evidence(public_id):
    doc = own_document(public_id)
    return ok({
        "document": document_json(doc),
        "signatory": {"signatoryId": doc.signatory.external_id, "fullName": doc.signatory.full_name,
                      "segment": doc.signatory.segment},
        "signatures": [{
            "signedAt": iso(e.signed_at), "certificateSerial": e.certificate_serial, "level": e.signature_level,
            "originalSha256": e.original_sha256, "signedSha256": e.signed_sha256,
            "timestamp": e.timestamp_info, "consent": e.consent,
        } for e in doc.events],
        "deposits": [{"attempt": d.attempt, "status": d.status, "file": d.remote_file, "sha256": d.sha256,
                      "at": iso(d.created_at), "message": d.message} for d in doc.deposit_logs],
    })


@bp.get("/signatories/<signatory_id>/documents")
@require_client
def signatory_documents(signatory_id):
    sig = db.session.query(Signatory).filter_by(client_id=g.client.id, external_id=signatory_id).one_or_none()
    if sig is None:
        raise api_error("SIGNATORY_NOT_FOUND")
    page = max(int(request.args.get("page", 1)), 1)
    size = min(max(int(request.args.get("pageSize", 20)), 1), 100)
    q = db.session.query(Document).filter_by(client_id=g.client.id, signatory_id=sig.id)
    if request.args.get("signedOnly", "true").lower() != "false":
        q = q.filter(Document.status.in_(DocumentStatus.SUCCESSFUL))
    start, end = parse_date("from"), parse_date("to")
    f = stats.Filters(start=start, end=end)
    if start or end:
        q = q.filter(Document.created_at >= f.start_dt, Document.created_at < f.end_dt)
    total = q.count()
    docs = q.order_by(Document.created_at.desc()).offset((page - 1) * size).limit(size).all()
    return ok([document_json(d) for d in docs], pagination={"page": page, "pageSize": size, "total": total})


@bp.post("/documents/<public_id>/deposit")
@require_client
def redeposit(public_id):
    doc = own_document(public_id)
    if not doc.signed_key:
        raise api_error("VALIDATION_ERROR", "Only signed documents can be deposited.", "status")
    body = request.get_json(silent=True) or {}
    if body.get("targetId"):
        from ..models import DepositTarget

        t = db.session.get(DepositTarget, int(body["targetId"]))
        if t is None or t.client_id != g.client.id:
            raise api_error("DEPOSIT_TARGET_NOT_FOUND", field="targetId")
        doc.deposit_target_id = t.id
    if not doc.deposit_target_id:
        raise api_error("DEPOSIT_TARGET_NOT_FOUND", "No deposit target configured for this document.")
    audit.record("document.redeposit_requested", object_type="document", object_id=doc.public_id)
    db.session.commit()
    deposit.schedule(doc.id)
    return ok(document_json(doc), 202)


# --------------------------------------------------------------------------- BI
@bp.get("/stats/summary")
@require_client
def stats_summary():
    return ok(stats.summary(stats_filters()))


@bp.get("/stats/oba-contracts")
@require_client
def stats_oba():
    return ok(stats.segment_contracts(stats_filters(), request.args.get("segment", "OBA").upper()))


@bp.get("/stats/oba-contracts/by-channel")
@require_client
def stats_oba_channel():
    return ok(stats.segment_contracts(stats_filters(), request.args.get("segment", "OBA").upper(), by_channel=True))


# --------------------------------------------------------------------------- certificate
def _cert_or_404():
    cert = pki.current_certificate()
    if cert is None:
        raise api_error("CERT_NOT_CONFIGURED")
    return cert


@bp.get("/certificate")
@require_client
def certificate():
    c = _cert_or_404()
    return ok({"serialNumber": c.serial_number, "subject": c.subject, "issuer": c.issuer,
               "validFrom": iso(c.valid_from), "validTo": iso(c.valid_to), "status": c.validity_status,
               "daysToExpiry": c.days_to_expiry, "sha256Fingerprint": c.fingerprint})


@bp.get("/certificate/usage")
@require_client
def certificate_usage():
    c = _cert_or_404()
    mine = db.session.query(Document).filter(Document.client_id == g.client.id,
                                             Document.status.in_(DocumentStatus.SUCCESSFUL))
    f = stats_filters()
    period = f.apply(mine).count()
    return ok({"serialNumber": c.serial_number, "volumeTotal": c.volume_total, "volumeUsed": c.volume_used,
               "volumeRemaining": c.volume_remaining, "documentsSigned": c.documents_signed,
               "documentsSignedByYou": mine.count(), "documentsSignedByYouInPeriod": period,
               "period": f.as_dict()})


# --------------------------------------------------------------------------- verification
@bp.post("/verify")
def verify_upload():
    if request.mimetype == "multipart/form-data":
        f = request.files.get("document")
        if f is None:
            raise api_error("VALIDATION_ERROR", "Multipart field 'document' is required.", "document")
        data = f.read()
    else:
        data = signing.decode_base64_pdf(json_body().get("document"))
    result = verification.validate(data)
    audit.record("document.verified", actor_type="public", details={"sha256": result["sha256"], "valid": result["valid"]},
                 commit=True)
    return ok(result)


@bp.get("/verify/<token>")
def verify_token(token):
    doc = db.session.query(Document).filter_by(verify_token=token).one_or_none()
    if doc is None:
        raise api_error("NOT_FOUND", "Unknown verification code.")
    return ok({"documentId": doc.public_id, "status": doc.status,
               "signatory": verification.mask_name(doc.signatory.full_name),
               "signedAt": iso(doc.signed_at), "signedSha256": doc.signed_sha256,
               "certificateSerial": doc.certificate.serial_number if doc.certificate else None,
               "valid": doc.status in DocumentStatus.SUCCESSFUL})


# --------------------------------------------------------------------------- templates
@bp.get("/templates")
@require_client
def templates():
    rows = (db.session.query(Template).filter(Template.active.is_(True))
            .filter((Template.client_id == g.client.id) | (Template.client_id.is_(None)))
            .order_by(Template.code, Template.version.desc()).all())
    return ok([{"templateId": t.id, "code": t.code, "name": t.name, "version": t.version,
                "fields": t.fields, "pageCount": t.page_count, "description": t.description} for t in rows])


# --------------------------------------------------------------------------- agreements (multi-recipient)
def agreement_json(doc: Document) -> dict:
    from ..services import agreements as agr

    data = document_json(doc)
    active = {r.id for r in agr.active_recipients(doc)} if doc.workflow == "agreement" else set()
    data.update({
        "workflow": doc.workflow, "routing": doc.routing, "message": doc.message,
        "expiresAt": iso(doc.expires_at), "completedAt": iso(doc.completed_at), "cancelledAt": iso(doc.cancelled_at),
        "scheduledAt": iso(doc.scheduled_at), "driveFileId": doc.drive_file_id,
        "recipients": [{"recipientId": r.id, "order": r.order_index, "role": r.role, "name": r.name, "email": r.email,
                        "status": r.status, "authMethod": r.auth_method, "waitingOn": r.id in active,
                        "sentAt": iso(r.sent_at), "viewedAt": iso(r.viewed_at), "actedAt": iso(r.acted_at),
                        "declineReason": r.decline_reason} for r in doc.recipients],
    })
    return data


@bp.post("/agreements")
@require_client
def create_agreement():
    from ..services import agreements as agr

    body = json_body()
    tpl = None
    if body.get("templateId") or body.get("templateCode"):
        tpl = signing.find_template(g.client, body.get("templateId") or body.get("templateCode"))
        pdf = fill_template(storage.load(tpl.storage_key), body.get("data") or {})
    else:
        pdf = signing.decode_base64_pdf(body.get("document"))
    dep = body.get("deposit", "default")
    target = "default" if dep in ("default", True, None) else (None if dep is False else (dep or {}).get("targetId"))
    if isinstance(target, int):
        from ..models import DepositTarget

        t = db.session.get(DepositTarget, target)
        if t is None or t.client_id != g.client.id:
            raise api_error("DEPOSIT_TARGET_NOT_FOUND", field="deposit.targetId")
    channel = (body.get("channel") or "web").lower()
    from ..models import CHANNELS

    if channel not in CHANNELS:
        raise api_error("VALIDATION_ERROR", f"'channel' must be one of {', '.join(CHANNELS)}.", "channel")
    send_at = None
    if body.get("sendAt"):
        try:
            send_at = datetime.fromisoformat(str(body["sendAt"]).replace("Z", "+00:00"))
        except ValueError:
            raise api_error("VALIDATION_ERROR", "'sendAt' must be an ISO 8601 date-time.", "sendAt") from None
        if send_at.tzinfo is None:
            raise api_error("VALIDATION_ERROR", "'sendAt' needs a time zone (e.g. 2026-12-03T08:00:00Z).", "sendAt")
    drive = body.get("saveToDrive")
    key = request.headers.get("Idempotency-Key")
    if key:
        existing = db.session.query(Document).filter_by(client_id=g.client.id, idempotency_key=key).one_or_none()
        if existing is not None:
            return ok(agreement_json(existing), 200, replayed=True)
    doc = agr.create(
        g.client, pdf=pdf, title=body.get("title") or (tpl.name if tpl else ""), recipients=body.get("recipients"),
        routing=body.get("routing", "sequential"), message=body.get("message"),
        expires_days=body.get("expiresInDays"), reminder_days=body.get("reminderEveryDays"),
        initials=bool(body.get("initials")), channel=channel, external_reference=body.get("externalReference"),
        idempotency_key=key, callback_url=body.get("callbackUrl"), deposit_target_id=target, template=tpl,
        segment=body.get("segment"), send_at=send_at, save_to_drive=None if drive is None else bool(drive),
        save_contacts=bool(body.get("saveContacts", True)), pdf_language=body.get("language"))
    db.session.refresh(doc)
    return ok(agreement_json(doc), 201)


@bp.get("/agreements")
@require_client
def list_agreements():
    q = db.session.query(Document).filter_by(client_id=g.client.id, workflow="agreement")
    if request.args.get("status"):
        q = q.filter(Document.status == request.args["status"])
    page = max(int(request.args.get("page", 1)), 1)
    size = min(max(int(request.args.get("pageSize", 20)), 1), 100)
    total = q.count()
    docs = q.order_by(Document.created_at.desc()).offset((page - 1) * size).limit(size).all()
    return ok([agreement_json(d) for d in docs], pagination={"page": page, "pageSize": size, "total": total})


@bp.get("/agreements/<public_id>")
@require_client
def get_agreement(public_id):
    return ok(agreement_json(own_document(public_id)))


@bp.post("/agreements/<public_id>/remind")
@require_client
def remind_agreement(public_id):
    from ..services import agreements as agr

    doc = own_document(public_id)
    n = agr.remind(doc, actor=g.client.code)
    return ok({"reminded": n, **agreement_json(doc)})


@bp.post("/agreements/<public_id>/cancel")
@require_client
def cancel_agreement(public_id):
    from ..services import agreements as agr

    doc = own_document(public_id)
    agr.cancel(doc, (request.get_json(silent=True) or {}).get("reason", ""), g.client.code)
    return ok(agreement_json(doc))


@bp.get("/agreements/<public_id>/audit-report")
@require_client
def agreement_audit_report(public_id):
    from ..services import agreements as agr

    doc = own_document(public_id)
    return Response(agr.audit_report_pdf(doc), mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="audit-report-{doc.public_id[:8]}.pdf"'})

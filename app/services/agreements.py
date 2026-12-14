"""Multi-recipient agreements (Adobe Sign style): routing, signing ceremony actions,
decline / delegate / cancel, reminders, expiry, completion and sealing."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import re
import secrets
import uuid
from datetime import datetime, timedelta

from flask import current_app
from PIL import Image

from .. import audit, storage
from ..errors import ApiError, api_error
from ..extensions import db
from ..models import (
    AuditLog,
    Client,
    Document,
    DocumentStatus,
    Recipient,
    SignatureEvent,
    Signatory,
    Template,
    User,
    _aware,
    utcnow,
)
from ..security import encrypt_bytes, sha256_hex
from . import agreement_pdf, deposit, jobs, mailer, pdf_tools, pki, webhooks
from .signing import seal_pdf
from . import urls

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ACTIVE_ROLES = ("signer", "approver")
MAX_RECIPIENTS = 25


def public_url(path: str) -> str:
    return f"{urls.base_url()}{path}"


def sign_url(r: Recipient) -> str:
    return public_url(f"/s/{r.token}")


# --------------------------------------------------------------------------- creation
def _clean_recipients(items) -> list[dict]:
    if not isinstance(items, list) or not items:
        raise api_error("VALIDATION_ERROR", "Add at least one recipient.", "recipients")
    if len(items) > MAX_RECIPIENTS:
        raise api_error("VALIDATION_ERROR", f"At most {MAX_RECIPIENTS} recipients.", "recipients")
    out = []
    for i, r in enumerate(items):
        if not isinstance(r, dict):
            raise api_error("VALIDATION_ERROR", "Each recipient must be an object.", f"recipients[{i}]")
        name, email = (r.get("name") or "").strip(), (r.get("email") or "").strip().lower()
        if not name:
            raise api_error("VALIDATION_ERROR", "Recipient name is required.", f"recipients[{i}].name")
        if not EMAIL_RE.match(email):
            raise api_error("VALIDATION_ERROR", f"'{email}' is not a valid e-mail.", f"recipients[{i}].email")
        role = (r.get("role") or "signer").lower()
        if role not in Recipient.ROLES:
            raise api_error("VALIDATION_ERROR", "role must be signer, approver or cc.", f"recipients[{i}].role")
        auth = (r.get("authMethod") or "none").lower()
        if auth not in ("none", "email_otp", "sms_otp", "access_code"):
            raise api_error("VALIDATION_ERROR", "authMethod must be none, email_otp, sms_otp or access_code.",
                            f"recipients[{i}].authMethod")
        notify = (r.get("notifyBy") or "email").lower()
        if notify not in ("email", "sms", "whatsapp"):
            raise api_error("VALIDATION_ERROR", "notifyBy must be email, sms or whatsapp.", f"recipients[{i}].notifyBy")
        phone = None
        if r.get("phone"):
            from . import sms

            cfg = sms.config()
            phone = sms.normalize(str(r["phone"]), cfg.default_country if cfg else "+228")
            if phone is None:
                raise api_error("VALIDATION_ERROR", f"'{r['phone']}' is not a valid phone number.",
                                f"recipients[{i}].phone")
        if (auth == "sms_otp" or notify != "email") and not phone:
            raise api_error("VALIDATION_ERROR", f"A mobile number is needed for {name or 'this recipient'} "
                            "(SMS / WhatsApp).", f"recipients[{i}].phone")
        code = str(r.get("accessCode") or "").strip()
        if auth == "access_code" and len(code) < 4:
            raise api_error("VALIDATION_ERROR", "Access code of at least 4 characters required.",
                            f"recipients[{i}].accessCode")
        placement = r.get("placement")
        if placement is not None and not (isinstance(placement, dict) and "page" in placement):
            raise api_error("VALIDATION_ERROR", "placement must be {page, x, y[, width, height]}.",
                            f"recipients[{i}].placement")
        out.append({"name": name[:200], "email": email, "role": role, "auth": auth, "code": code,
                    "order": int(r.get("order") or i + 1), "phone": phone, "notify": notify, "placement": placement,
                    "signatoryId": r.get("signatoryId"), "segment": r.get("segment"),
                    "language": r.get("language")})
    if not any(r["role"] in ACTIVE_ROLES for r in out):
        raise api_error("VALIDATION_ERROR", "At least one signer or approver is required.", "recipients")
    return out


def _code_hash(token: str, code: str) -> str:
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"{token}:{code.strip().upper()}".encode(), hashlib.sha256).hexdigest()


def create(
    client: Client,
    *,
    pdf: bytes,
    title: str,
    recipients: list,
    sender: User | None = None,
    routing: str = "sequential",
    message: str | None = None,
    expires_days: int | None = None,
    reminder_days: int | None = None,
    initials: bool = False,
    channel: str = "web",
    external_reference: str | None = None,
    idempotency_key: str | None = None,
    callback_url: str | None = None,
    deposit_target_id: int | str | None = "default",
    template: Template | None = None,
    segment: str | None = None,
    bulk_id: str | None = None,
    send_at: datetime | None = None,
    save_to_drive: bool | None = None,
    sign_link_id: int | None = None,
    save_contacts: bool = False,
    pdf_language: str | None = None,
) -> Document:
    if not client.is_operational:
        raise api_error("FORBIDDEN", "This organisation is not active.")
    clean = _clean_recipients(recipients)
    routing = routing if routing in ("sequential", "parallel") else "sequential"
    title = (title or "").strip() or "Document"
    key = idempotency_key or f"agr-{uuid.uuid4().hex}"
    if db.session.query(Document.id).filter_by(client_id=client.id, idempotency_key=key).first():
        raise api_error("DUPLICATE_REQUEST")
    pdf = pdf_tools.strip_content_credentials(pdf)
    info = pdf_tools.validate_pdf(pdf, current_app.config["MAX_UPLOAD_MB"])
    if deposit_target_id == "default":
        from ..models import DepositTarget

        default = db.session.query(DepositTarget).filter_by(client_id=client.id, is_default=True, active=True).first()
        deposit_target_id = default.id if default else None

    first = next(r for r in clean if r["role"] in ACTIVE_ROLES)
    ext_id = (first.get("signatoryId") or first["email"])[:100]
    sig = db.session.query(Signatory).filter_by(client_id=client.id, external_id=ext_id).one_or_none()
    if sig is None:
        sig = Signatory(client_id=client.id, external_id=ext_id, full_name=first["name"])
        db.session.add(sig)
    sig.full_name, sig.email = first["name"], first["email"]
    if first.get("phone"):
        sig.phone = first["phone"]
    seg = first.get("segment") or segment
    if seg:
        sig.segment = str(seg).upper()[:50]
    db.session.flush()

    days = expires_days if expires_days is not None else current_app.config["AGREEMENT_DEFAULT_EXPIRY_DAYS"]
    scheduled = None
    if send_at is not None:
        send_at = _aware(send_at)
        if send_at > utcnow() + timedelta(days=366):
            raise api_error("VALIDATION_ERROR", "Schedule at most one year ahead.", "send_at")
        if send_at > utcnow() + timedelta(minutes=1):
            scheduled = send_at
    start = scheduled or utcnow()
    options = {"initials": bool(initials), "fingerprint": key}
    if pdf_language in ("en", "fr"):
        options["pdf_language"] = pdf_language
    if save_to_drive is not None:
        options["save_to_drive"] = bool(save_to_drive)
    doc = Document(
        client_id=client.id, signatory_id=sig.id, template_id=template.id if template else None,
        deposit_target_id=deposit_target_id, external_reference=(external_reference or title)[:120],
        idempotency_key=key, channel=channel, title=title[:255],
        status=DocumentStatus.SCHEDULED if scheduled else DocumentStatus.OUT_FOR_SIGNATURE,
        options=options, workflow="agreement", routing=routing, scheduled_at=scheduled, sign_link_id=sign_link_id,
        sender_user_id=sender.id if sender else None, message=(message or None),
        expires_at=start + timedelta(days=days) if days else None,
        reminder_days=reminder_days or None, original_key=storage.save(pdf, "original"),
        original_sha256=sha256_hex(pdf), size_bytes=len(pdf), page_count=info.page_count,
        verify_token=secrets.token_urlsafe(24), callback_url=callback_url, bulk_id=bulk_id,
    )
    db.session.add(doc)
    db.session.flush()
    order_map = {}
    if routing == "sequential":
        # normalise orders to 1..n while keeping equal orders as parallel groups
        for o in sorted({r["order"] for r in clean}):
            order_map[o] = len(order_map) + 1
    for r in clean:
        rec = Recipient(document_id=doc.id, order_index=order_map.get(r["order"], 1), role=r["role"],
                        name=r["name"], email=r["email"], phone=r.get("phone"), token=secrets.token_urlsafe(32),
                        auth_method=r["auth"], placement=r["placement"], notify_channel=r.get("notify"),
                        language=r.get("language") if r.get("language") in ("en", "fr") else None)
        if r["auth"] == "access_code":
            rec.access_code_hash = _code_hash(rec.token, r["code"])
        db.session.add(rec)
    db.session.flush()
    if save_contacts:
        remember_contacts(client.id, clean)
    audit.record("agreement.created", object_type="document", object_id=doc.public_id, client_id=client.id,
                 details={"title": title, "routing": routing, "recipients": len(clean),
                          "sender": sender.email if sender else client.code,
                          "scheduled": scheduled.isoformat() if scheduled else None})
    db.session.commit()
    if not scheduled:
        advance(doc)
        jobs.submit(webhooks.send, doc.id, "agreement.sent")
    return doc


def remember_contacts(client_id: int, recipients: list[dict]) -> None:
    """Add new recipients to the organisation's address book and count usage."""
    from ..models import Contact

    for r in recipients:
        c = db.session.query(Contact).filter_by(client_id=client_id, email=r["email"]).one_or_none()
        if c is None:
            c = Contact(client_id=client_id, email=r["email"], name=r["name"], phone=r.get("phone") or None,
                        documents_sent=0)
            db.session.add(c)
        c.documents_sent = (c.documents_sent or 0) + 1
        c.last_used_at = utcnow()
    db.session.flush()


def send_now(doc: Document, actor: str = "system") -> None:
    """Send a scheduled agreement immediately (or when its time has come)."""
    if doc.status != DocumentStatus.SCHEDULED:
        raise api_error("VALIDATION_ERROR", "This document is not scheduled.", "status")
    if not doc.client.is_operational:
        return
    days = None
    if doc.expires_at and doc.scheduled_at:
        days = (_aware(doc.expires_at) - _aware(doc.scheduled_at)).days
    doc.status = DocumentStatus.OUT_FOR_SIGNATURE
    if days:
        doc.expires_at = utcnow() + timedelta(days=days)
    audit.record("agreement.scheduled_send", object_type="document", object_id=doc.public_id,
                 client_id=doc.client_id, details={"by": actor},
                 actor_type="system" if actor == "system" else None)
    db.session.commit()
    advance(doc)
    jobs.submit(webhooks.send, doc.id, "agreement.sent")


def send_due_scheduled() -> int:
    due = db.session.query(Document).filter(Document.status == DocumentStatus.SCHEDULED,
                                            Document.scheduled_at <= utcnow()).limit(200).all()
    for doc in due:
        send_now(doc)
    return len(due)


# --------------------------------------------------------------------------- drafts (Zoho-style wizard)
def create_draft(client: Client, *, pdf: bytes, title: str, sender: User, template: Template | None = None,
                 self_sign: bool = False, folder_id: int | None = None, channel: str = "web") -> Document:
    """Step 1 of the send wizard: the document exists as a draft; recipients and fields come next."""
    from . import fields as fieldsvc

    if not client.is_operational:
        raise api_error("FORBIDDEN", "This organisation is not active.")
    pdf = pdf_tools.strip_content_credentials(pdf)
    info = pdf_tools.validate_pdf(pdf, current_app.config["MAX_UPLOAD_MB"])
    ext_id = f"user:{sender.id}"
    sig = db.session.query(Signatory).filter_by(client_id=client.id, external_id=ext_id).one_or_none()
    if sig is None:
        sig = Signatory(client_id=client.id, external_id=ext_id, full_name=sender.name, email=sender.email)
        db.session.add(sig)
        db.session.flush()
    key = f"draft-{uuid.uuid4().hex}"
    doc = Document(
        client_id=client.id, signatory_id=sig.id, template_id=template.id if template else None,
        external_reference=(title or "Document")[:120], idempotency_key=key, channel=channel,
        title=(title or "Document").strip()[:255], status=DocumentStatus.DRAFT, workflow="agreement",
        routing=(template.routing if template and template.routing else "sequential"),
        options={"initials": False, "fingerprint": key, "self": bool(self_sign)},
        sender_user_id=sender.id, message=template.message if template else None, folder_id=folder_id,
        original_key=storage.save(pdf, "original"), original_sha256=sha256_hex(pdf), size_bytes=len(pdf),
        page_count=info.page_count, verify_token=secrets.token_urlsafe(24),
    )
    db.session.add(doc)
    db.session.flush()
    if self_sign:
        db.session.add(Recipient(document_id=doc.id, order_index=1, role="signer", name=sender.name,
                                 email=sender.email, token=secrets.token_urlsafe(32)))
    elif template and template.roles:
        for i, role in enumerate(sorted(template.roles, key=lambda r: r.get("order", 0)), start=1):
            db.session.add(Recipient(document_id=doc.id, order_index=int(role.get("order") or i),
                                     role=role.get("role", "signer"), name="", email="",
                                     token=secrets.token_urlsafe(32), role_key=role["key"],
                                     role_name=role.get("name")))
    db.session.flush()
    db.session.refresh(doc)
    if template and template.roles:
        fieldsvc.copy_template_fields(template, doc)
    audit.record("agreement.draft_created", object_type="document", object_id=doc.public_id, client_id=client.id,
                 details={"title": doc.title, "template": template.name if template else None, "self": self_sign})
    db.session.commit()
    return doc


def _require_draft(doc: Document) -> None:
    if doc.status != DocumentStatus.DRAFT:
        raise api_error("VALIDATION_ERROR", "This document was already sent.", "status")


def set_recipients(doc: Document, items: list[dict], routing: str = "sequential") -> None:
    """Save the recipients of a draft, keeping existing rows (and their fields) where the id matches."""
    from ..models import Field

    _require_draft(doc)
    if not items:
        raise api_error("VALIDATION_ERROR", "Add at least one recipient.", "recipients")
    clean = _clean_recipients(items)
    for c, raw in zip(clean, items):
        c["id"] = raw.get("id")
        c["language"] = raw.get("language") if raw.get("language") in ("en", "fr") else None
    doc.routing = routing if routing in ("sequential", "parallel") else "sequential"
    existing = {r.id: r for r in doc.recipients}
    keep = set()
    for c in clean:
        rid = int(c["id"]) if str(c.get("id") or "").isdigit() and int(c["id"]) in existing else None
        rec = existing.get(rid) if rid else None
        if rec is None:
            rec = Recipient(document_id=doc.id, token=secrets.token_urlsafe(32))
            db.session.add(rec)
        rec.name, rec.email, rec.role, rec.auth_method = c["name"], c["email"], c["role"], c["auth"]
        rec.language = c.get("language") or rec.language
        rec.phone, rec.notify_channel = c.get("phone"), c.get("notify")
        rec.order_index = c["order"] if doc.routing == "sequential" else 1
        rec.access_code_hash = _code_hash(rec.token, c["code"]) if c["auth"] == "access_code" else None
        db.session.flush()
        keep.add(rec.id)
    for rid, rec in existing.items():
        if rid not in keep:
            db.session.query(Field).filter_by(recipient_id=rid).delete()
            db.session.delete(rec)
    # copies (cc) never have fields
    for rec in doc.recipients:
        if rec.role == "cc":
            db.session.query(Field).filter_by(recipient_id=rec.id).delete()
    db.session.commit()
    db.session.refresh(doc)


def send_draft(doc: Document, *, actor: User | None = None, send_at: datetime | None = None,
               expires_days: int | None = None, reminder_days: int | None = None, message: str | None = None,
               save_to_drive: bool | None = None, deposit: bool = False, initials: bool = False,
               save_contacts: bool = True) -> Document:
    """Last step of the wizard (or Sign Myself): validate, then send or schedule."""
    from . import fields as fieldsvc

    _require_draft(doc)
    if not doc.client.is_operational:
        raise api_error("FORBIDDEN", "This organisation is not active.")
    recips = list(doc.recipients)
    bad = [r for r in recips if not r.name or not EMAIL_RE.match(r.email or "")]
    if bad:
        raise api_error("VALIDATION_ERROR", f"Enter a name and e-mail for {bad[0].role_name or 'every recipient'}.",
                        "recipients")
    if not any(r.role in ACTIVE_ROLES for r in recips):
        raise api_error("VALIDATION_ERROR", "At least one signer or approver is required.", "recipients")
    problems = fieldsvc.check_ready(doc)
    if problems:
        raise api_error("VALIDATION_ERROR", " ".join(problems) + " Add one in the Place fields step.", "fields")
    first = next(r for r in recips if r.role in ACTIVE_ROLES)
    sig = db.session.query(Signatory).filter_by(client_id=doc.client_id, external_id=first.email[:100]).one_or_none()
    if sig is None:
        sig = Signatory(client_id=doc.client_id, external_id=first.email[:100], full_name=first.name)
        db.session.add(sig)
    sig.full_name, sig.email = first.name, first.email
    db.session.flush()
    doc.signatory_id = sig.id
    days = expires_days if expires_days is not None else current_app.config["AGREEMENT_DEFAULT_EXPIRY_DAYS"]
    scheduled = None
    if send_at is not None and _aware(send_at) > utcnow() + timedelta(minutes=1):
        scheduled = _aware(send_at)
    start = scheduled or utcnow()
    doc.expires_at = start + timedelta(days=days) if days else None
    doc.reminder_days = reminder_days or None
    if message is not None:
        doc.message = message or None
    opts = dict(doc.options or {})
    opts["initials"] = bool(initials)
    if save_to_drive is not None:
        opts["save_to_drive"] = bool(save_to_drive)
    doc.options = opts
    if deposit:
        from ..models import DepositTarget

        t = db.session.query(DepositTarget).filter_by(client_id=doc.client_id, is_default=True, active=True).first()
        doc.deposit_target_id = t.id if t else None
    doc.scheduled_at = scheduled
    doc.status = DocumentStatus.SCHEDULED if scheduled else DocumentStatus.OUT_FOR_SIGNATURE
    doc.created_at = utcnow()
    if save_contacts and not opts.get("self"):
        remember_contacts(doc.client_id, [{"email": r.email, "name": r.name} for r in recips])
    audit.record("agreement.created", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 details={"title": doc.title, "routing": doc.routing, "recipients": len(recips),
                          "sender": actor.email if actor else None, "fields": fieldsvc.document_has_fields(doc),
                          "scheduled": scheduled.isoformat() if scheduled else None,
                          "self": bool(opts.get("self"))})
    db.session.commit()
    if not scheduled:
        advance(doc)
        if not opts.get("self"):
            jobs.submit(webhooks.send, doc.id, "agreement.sent")
    return doc


def discard_draft(doc: Document) -> None:
    from ..models import Field

    _require_draft(doc)
    db.session.query(Field).filter_by(document_id=doc.id).delete()
    for r in list(doc.recipients):
        db.session.delete(r)
    audit.record("agreement.draft_deleted", object_type="document", object_id=doc.public_id, client_id=doc.client_id)
    db.session.delete(doc)
    db.session.commit()


# --------------------------------------------------------------------------- routing
def active_recipients(doc: Document) -> list[Recipient]:
    pending = [r for r in doc.recipients if r.role in ACTIVE_ROLES and r.status in ("waiting", "sent", "viewed")]
    if not pending:
        return []
    if doc.routing == "parallel":
        return pending
    step = min(r.order_index for r in pending)
    return [r for r in pending if r.order_index == step]


def advance(doc: Document) -> None:
    """Send the next step, or complete the agreement when everyone has acted."""
    if doc.status != DocumentStatus.OUT_FOR_SIGNATURE:
        return
    current = active_recipients(doc)
    if not current:
        finalize(doc)
        return
    for r in current:
        if r.status == "waiting":
            r.status, r.sent_at = "sent", utcnow()
            _send_request(doc, r)
            audit.record("agreement.sent", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                         details={"recipient": r.email, "role": r.role}, actor_type="system")
    db.session.commit()


def _sender_name(doc: Document) -> str:
    return doc.sender.name if doc.sender else doc.client.name


def _send_request(doc: Document, r: Recipient, reminder: bool = False) -> None:
    if (doc.options or {}).get("self"):
        return  # Sign Myself: the sender signs straight away in the console
    mailer.send(
        lang=mailer.language_for(r.email, doc.client, r),
        to_email=r.email, to_name=r.name, client=doc.client, document_id=doc.id,
        kind="reminder" if reminder else "sign_request",
        subject=("Reminder: " if reminder else "") + f"{'Approve' if r.role == 'approver' else 'Sign'}: {doc.title}",
        template="sign_request", title=doc.title, sender_name=_sender_name(doc), message=doc.message,
        role=r.role, url=sign_url(r), expires_at=doc.expires_at, reminder=reminder,
        access_code_hint=r.auth_method == "access_code",
    )
    from . import sms

    sms.notify_recipient(doc, r, "reminder" if reminder else "sign_request", sender=_sender_name(doc),
                         action="approve" if r.role == "approver" else "sign", url=sign_url(r))


def _notice(doc: Document, to: list[tuple[str, str]], subject: str, heading: str, paragraphs: list[str],
            url: str | None = None, button: str | None = None, kind: str = "notice", attach_signed: bool = False) -> None:
    seen = set()
    for email, name in to:
        if not email or email in seen:
            continue
        seen.add(email)
        rec = next((x for x in doc.recipients if x.email == email), None)
        mailer.send(to_email=email, to_name=name, client=doc.client, document_id=doc.id, kind=kind,
                    lang=mailer.language_for(email, doc.client, rec),
                    subject=subject, template="notice", heading=heading, paragraphs=paragraphs, url=url, button=button,
                    attach_signed=attach_signed)


def _sender_contact(doc: Document) -> list[tuple[str, str]]:
    if doc.sender:
        return [(doc.sender.email, doc.sender.name)]
    if doc.client.contact_email:
        return [(doc.client.contact_email, doc.client.contact_name or doc.client.name)]
    return []


# --------------------------------------------------------------------------- ceremony actions
def by_token(token: str) -> Recipient | None:
    return db.session.query(Recipient).filter_by(token=token).one_or_none()


def can_act(r: Recipient) -> bool:
    doc = r.document
    return doc.status == DocumentStatus.OUT_FOR_SIGNATURE and r in active_recipients(doc)


def mark_viewed(r: Recipient, ip: str | None, ua: str | None) -> None:
    if r.status == "sent":
        r.status, r.viewed_at, r.ip, r.user_agent = "viewed", utcnow(), ip, (ua or "")[:300]
        doc = r.document
        doc.first_viewed_at = doc.first_viewed_at or r.viewed_at
        audit.record("agreement.viewed", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                     actor_type="public", actor_label=r.email, details={"ip": ip})
        if doc.client.notifications["sender_on_view"] and not (doc.options or {}).get("self"):
            _notice(doc, _sender_contact(doc), f"Viewed: {doc.title}", f"{r.name} opened your document",
                    [f'{r.name} ({r.email}) opened "{doc.title}".'], url=public_url(f"/documents/{doc.public_id}"),
                    button="Open in the console")
        db.session.commit()
        jobs.submit(webhooks.send, doc.id, "recipient.viewed", recipient=r.email)


def issue_email_otp(r: Recipient) -> int:
    """Send a one-time code by e-mail, or by SMS when the recipient's check is an SMS code.
    Returns 0, or the seconds to wait when codes are being requested too often."""
    from . import auth_guard

    wait = auth_guard.send_wait(r.auth_guard)
    if wait:
        return wait
    r.auth_guard = auth_guard.record_send(r.auth_guard)
    code = f"{secrets.randbelow(10**6):06d}"
    r.otp = {"hash": _code_hash(r.token, code), "exp": (utcnow() + timedelta(minutes=10)).isoformat(), "tries": 0}
    if r.auth_method == "sms_otp" and r.phone:
        from . import sms

        sms.notify_recipient(r.document, r, "otp", code=code, minutes=10)
    else:
        mailer.send(to_email=r.email, to_name=r.name, client=r.document.client, document_id=r.document_id, kind="otp",
                    lang=mailer.language_for(r.email, r.document.client, r),
                    subject=f"Your code for {r.document.title}", template="otp", title=r.document.title, code=code,
                    minutes=10)
    audit.record("agreement.otp_sent", object_type="document", object_id=r.document.public_id,
                 client_id=r.document.client_id, actor_type="system",
                 details={"recipient": r.email, "by": "sms" if r.auth_method == "sms_otp" else "email"})
    db.session.commit()
    return 0


issue_otp = issue_email_otp


def check_auth(r: Recipient, code: str) -> bool:
    from . import auth_guard

    code = (code or "").strip()
    if auth_guard.locked_for(r.auth_guard):
        return False
    if r.auth_method == "access_code":
        ok = hmac.compare_digest(r.access_code_hash or "", _code_hash(r.token, code))
    elif r.auth_method in ("email_otp", "sms_otp"):
        otp = dict(r.otp or {})
        if not otp or utcnow() > _aware(datetime.fromisoformat(otp["exp"])) or otp.get("tries", 0) >= 5:
            return False
        ok = hmac.compare_digest(otp["hash"], _code_hash(r.token, code))
        otp["tries"] = otp.get("tries", 0) + (0 if ok else 1)
        r.otp = otp
    else:
        ok = True
    r.auth_guard, locked = auth_guard.record_result(r.auth_guard, ok)
    audit.record("agreement.authenticated", object_type="document", object_id=r.document.public_id,
                 client_id=r.document.client_id, actor_type="public", actor_label=r.email,
                 result="success" if ok else "failure", details={"method": r.auth_method, "locked": locked})
    db.session.commit()
    if locked:
        doc = r.document
        _notice(doc, _sender_contact(doc), f"Signing locked: {doc.title}", "Too many wrong codes",
                [f"Someone entered {auth_guard.MAX_FAILURES} wrong identity codes for {r.name} ({r.email}) on "
                 f"\u201c{doc.title}\u201d. Signing is blocked for 30 minutes.",
                 "If this was not your recipient, consider recalling the document."],
                url=public_url(f"/documents/{doc.public_id}"), button="Open the document")
    return ok


def _signature_image(data_url: str) -> bytes:
    try:
        raw = base64.b64decode(data_url.split(",", 1)[-1], validate=False)
        if len(raw) > 600_000:
            raise ValueError("too large")
        img = Image.open(io.BytesIO(raw))
        img.load()
        img = img.convert("RGBA")
        img.thumbnail((900, 300))
        bbox = img.getbbox()
        if bbox is None:
            raise ValueError("empty")
        img = img.crop(bbox)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        raise api_error("VALIDATION_ERROR", "The signature image is empty or invalid.", "signature") from exc


def sign(r: Recipient, *, kind: str, value: str, ip: str | None, ua: str | None, consent: bool,
         values: dict | None = None, initials: str | None = None) -> None:
    if not can_act(r):
        raise api_error("VALIDATION_ERROR", "This document cannot be signed at this time.")
    if not consent:
        raise api_error("VALIDATION_ERROR", "Please agree to use electronic records and signatures.", "consent")
    opts = r.document.client.signer_options
    if r.role == "signer":
        if kind not in opts["modes"]:
            raise api_error("VALIDATION_ERROR", "This way of signing is not allowed by the sender.", "signature")
        if kind == "typed":
            text = (value or "").strip()
            if opts["lock_name"]:
                text = r.name
            if len(text) < 2:
                raise api_error("VALIDATION_ERROR", "Type your full name to sign.", "signature")
            r.signature_type, r.signature_text = "typed", text[:200]
        elif kind in ("drawn", "uploaded"):
            r.signature_type = kind
            r.signature_key = storage.save(_signature_image(value or ""), "signatures")
        else:
            raise api_error("VALIDATION_ERROR", "Choose how to sign.", "signature")
    from . import fields as fieldsvc

    if fieldsvc.for_recipient(r):
        ini = (initials or "").strip()
        if ini.startswith("data:"):
            ini = "img:" + storage.save(_signature_image(ini), "signatures")
        elif not ini:
            ini = pdf_tools.initials_of(r.name)
        fieldsvc.fill(r, values or {}, ini[:300])
    r.status = "signed" if r.role == "signer" else "approved"
    r.acted_at, r.ip, r.user_agent = utcnow(), ip, (ua or "")[:300]
    from . import stamps

    stamped = stamps.capture(r)
    doc = r.document
    audit.record(f"agreement.{r.status}", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 actor_type="public", actor_label=r.email,
                 details={"ip": ip, "method": r.signature_type, "auth": r.auth_method,
                          **({"stamp": r.signer_title or "official stamp"} if stamped else {})})
    remaining = [x for x in doc.recipients if x.role in ACTIVE_ROLES and x.status in ("waiting", "sent", "viewed")]
    if remaining and doc.client.notifications["sender_on_sign"] and not (doc.options or {}).get("self"):
        _notice(doc, _sender_contact(doc), f"{'Signed' if r.status == 'signed' else 'Approved'}: {doc.title}",
                f"{r.name} {'signed' if r.status == 'signed' else 'approved'} your document",
                [f'{r.name} ({r.email}) {r.status} "{doc.title}". Still waiting for {len(remaining)} '
                 f'recipient{"s" if len(remaining) != 1 else ""}.'],
                url=public_url(f"/documents/{doc.public_id}"), button="Open in the console")
    db.session.commit()
    jobs.submit(webhooks.send, doc.id, "recipient.signed", recipient=r.email)
    advance(doc)


def decline(r: Recipient, reason: str, ip: str | None) -> None:
    if not can_act(r):
        raise api_error("VALIDATION_ERROR", "This document cannot be declined at this time.")
    if not r.document.client.signer_options["allow_decline"]:
        raise api_error("FORBIDDEN", "Declining is turned off for this document. Contact the sender.")
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise api_error("VALIDATION_ERROR", "Please give a reason.", "reason")
    doc = r.document
    r.status, r.decline_reason, r.acted_at, r.ip = "declined", reason[:2000], utcnow(), ip
    doc.status = DocumentStatus.DECLINED
    doc.error_code, doc.error_message = "DECLINED", f"Declined by {r.name}: {reason}"[:2000]
    for other in doc.recipients:
        if other.id != r.id and other.status in ("waiting", "sent", "viewed"):
            other.status = "cancelled"
    audit.record("agreement.declined", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 actor_type="public", actor_label=r.email, details={"reason": reason[:300]})
    db.session.commit()
    _notice(doc, _sender_contact(doc), f"Declined: {doc.title}", f"{r.name} declined to sign",
            [f'"{doc.title}" was declined by {r.name} ({r.email}).', f"Reason: {reason}"])
    jobs.submit(webhooks.send, doc.id, "agreement.declined")


def delegate(r: Recipient, name: str, email: str, ip: str | None) -> Recipient:
    if not can_act(r):
        raise api_error("VALIDATION_ERROR", "This document cannot be delegated at this time.")
    if not r.document.client.signer_options["allow_delegate"]:
        raise api_error("FORBIDDEN", "Delegation is turned off for this document. Contact the sender.")
    name, email = (name or "").strip(), (email or "").strip().lower()
    if not name or not EMAIL_RE.match(email):
        raise api_error("VALIDATION_ERROR", "Enter the new recipient's name and a valid e-mail.", "email")
    if email == r.email:
        raise api_error("VALIDATION_ERROR", "Choose someone else.", "email")
    doc = r.document
    new = Recipient(document_id=doc.id, order_index=r.order_index, role=r.role, name=name[:200], email=email,
                    token=secrets.token_urlsafe(32), auth_method="none", placement=r.placement)
    db.session.add(new)
    db.session.flush()
    r.status, r.delegated_to_id, r.acted_at, r.ip = "delegated", new.id, utcnow(), ip
    from ..models import Field

    db.session.query(Field).filter_by(recipient_id=r.id).update({"recipient_id": new.id})
    audit.record("agreement.delegated", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 actor_type="public", actor_label=r.email, details={"to": email})
    db.session.commit()
    db.session.refresh(doc)
    advance(doc)
    return new


def cancel(doc: Document, reason: str, by: str) -> None:
    if doc.status not in (DocumentStatus.OUT_FOR_SIGNATURE, DocumentStatus.SCHEDULED):
        raise api_error("VALIDATION_ERROR", "Only documents out for signature can be cancelled.", "status")
    notify = [(r.email, r.name) for r in doc.recipients if r.status in ("sent", "viewed")]
    for r in doc.recipients:
        if r.status in ("waiting", "sent", "viewed"):
            r.status = "cancelled"
    doc.status, doc.cancelled_at, doc.cancel_reason = DocumentStatus.CANCELLED, utcnow(), (reason or "")[:1000]
    audit.record("agreement.cancelled", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 details={"reason": reason, "by": by})
    db.session.commit()
    _notice(doc, notify, f"Recalled: {doc.title}", "This document was recalled",
            [f'{_sender_name(doc)} recalled "{doc.title}". You do not need to do anything.']
            + ([f"Reason: {reason}"] if reason else []))
    jobs.submit(webhooks.send, doc.id, "agreement.cancelled")


def remind(doc: Document, actor: str = "system") -> int:
    if doc.status != DocumentStatus.OUT_FOR_SIGNATURE:
        return 0
    n = 0
    for r in active_recipients(doc):
        _send_request(doc, r, reminder=True)
        r.last_reminder_at, r.reminders_sent = utcnow(), (r.reminders_sent or 0) + 1
        n += 1
    audit.record("agreement.reminded", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 details={"recipients": n, "by": actor}, actor_type=None if actor != "system" else "system")
    db.session.commit()
    return n


# --------------------------------------------------------------------------- scheduler hooks
def run_due_reminders() -> int:
    now = utcnow()
    count = 0
    docs = db.session.query(Document).filter(Document.status == DocumentStatus.OUT_FOR_SIGNATURE,
                                             Document.reminder_days.isnot(None)).all()
    for doc in docs:
        due = False
        for r in active_recipients(doc):
            last = _aware(r.last_reminder_at or r.sent_at or doc.created_at)
            if now - last >= timedelta(days=doc.reminder_days):
                due = True
        if due:
            count += remind(doc)
    return count


def expire_overdue() -> int:
    now = utcnow()
    docs = db.session.query(Document).filter(Document.status == DocumentStatus.OUT_FOR_SIGNATURE,
                                             Document.expires_at.isnot(None), Document.expires_at < now).all()
    for doc in docs:
        doc.status = DocumentStatus.EXPIRED
        for r in doc.recipients:
            if r.status in ("waiting", "sent", "viewed"):
                r.status = "expired"
        audit.record("agreement.expired", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                     actor_type="system")
        db.session.commit()
        _notice(doc, _sender_contact(doc), f"Expired: {doc.title}", "A signature request expired",
                [f'"{doc.title}" expired before everyone signed.'])
        jobs.submit(webhooks.send, doc.id, "agreement.expired")
    return len(docs)


# --------------------------------------------------------------------------- completion
def audit_data(doc: Document, lang: str | None = None) -> dict:
    from .pdf_text import document_language, event, fmt_dt, t

    lang = lang or document_language(doc)
    recipients = []
    for r in doc.recipients:
        if r.role == "cc":
            recipients.append({"order": r.order_index, "name": r.name, "email": r.email, "role": t("copy", lang),
                               "status": t("receives the completed document", lang), "lines": []})
            continue
        lines = [t("Sent {when}", lang, when=fmt_dt(r.sent_at, lang))]
        if r.viewed_at:
            lines.append(t("Viewed {when}", lang, when=fmt_dt(r.viewed_at, lang)))
        if r.acted_at:
            key = {"signed": "Signed {when}", "approved": "Approved {when}", "declined": "Declined {when}",
                   "delegated": "Delegated {when}"}.get(r.status)
            verb = t(key, lang, when=fmt_dt(r.acted_at, lang)) if key else \
                f"{r.status.capitalize()} {fmt_dt(r.acted_at, lang)}"
            how = t(f" by {r.signature_type} signature", lang) if r.signature_type else ""
            check = t(r.auth_method.replace("_", " "), lang)
            lines.append(f"{verb}{how} · {t('IP {ip}', lang, ip=r.ip or '—')} · "
                         f"{t('identity check: {how}', lang, how=check)}")
        if r.user_agent:
            lines.append(t("Device: {ua}", lang, ua=r.user_agent[:100]))
        recipients.append({"order": r.order_index, "name": r.name, "email": r.email, "role": t(r.role, lang),
                           "status": t(r.status, lang), "lines": lines})
    events = [(e.created_at, f"{event(e.action, lang)}"
                             f"{' – ' + e.actor_label if e.actor_label else ''}"
                             f"{' (' + e.details.get('ip') + ')' if e.details.get('ip') else ''}")
              for e in db.session.query(AuditLog).filter_by(object_type="document", object_id=doc.public_id)
              .order_by(AuditLog.id)]
    done = doc.completed_at and doc.status != DocumentStatus.FAILED
    summary = [(t("Document", lang), doc.title), (t("Document ID", lang), doc.public_id),
               (t("Organisation", lang), doc.client.name), (t("Sent by", lang), f"{_sender_name(doc)}"),
               (t("Created", lang), fmt_dt(doc.created_at, lang)), (t("Completed", lang), fmt_dt(doc.completed_at, lang)),
               (t("Routing", lang), t(doc.routing, lang) if doc.routing else "—"),
               (t("Original SHA-256", lang), doc.original_sha256),
               (t("Status", lang), t("Completed status", lang) if done else doc.status.replace("_", " ").capitalize())]
    if (doc.options or {}).get("flattened_signatures"):
        summary.append((t("Earlier signatures", lang),
                        t("{n} digital signature(s) in the original, kept as images", lang,
                          n=doc.options["flattened_signatures"])))
    from . import ltv

    if ltv.tsa_url() or current_app.config.get("TEST_TIMESTAMPER") is not None:
        lvl = {"LTA": "PAdES B-LTA", "T": "PAdES B-T", "B": "PAdES B-B"}[ltv.level()]
        summary.append((t("Signature level", lang), lvl))
    return {"summary": summary, "recipients": recipients, "events": events}


def can_retry_seal(doc: Document) -> bool:
    pending = [r for r in doc.recipients if r.role in ACTIVE_ROLES and r.status in ("waiting", "sent", "viewed")]
    return doc.workflow == "agreement" and doc.status == DocumentStatus.FAILED and not pending


def retry_seal(doc: Document, actor: str | None = None) -> bool:
    """Everyone signed but sealing failed (certificate, timestamp…): try again. True when sealed."""
    if not can_retry_seal(doc):
        return False
    doc.status, doc.error_code, doc.error_message = DocumentStatus.OUT_FOR_SIGNATURE, None, None
    audit.record("agreement.seal_retried", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 **({"actor_label": actor} if actor else {}))
    db.session.commit()
    advance(doc)
    db.session.refresh(doc)
    return doc.status != DocumentStatus.FAILED


def retry_failed_seals(actor: str | None = None) -> tuple[int, int]:
    """After a certificate problem is fixed: seal every document that failed at sealing. (sealed, still failing)"""
    docs = db.session.query(Document).filter(Document.workflow == "agreement", Document.status == DocumentStatus.FAILED,
                                             Document.error_code == "SIGNING_FAILED").all()
    ok = bad = 0
    for doc in docs:
        if not can_retry_seal(doc):
            continue
        try:
            if retry_seal(doc, actor):
                ok += 1
            else:
                bad += 1
        except Exception:  # noqa: BLE001
            db.session.rollback()
            bad += 1
    return ok, bad


def finalize(doc: Document) -> None:
    doc.status = DocumentStatus.PROCESSING
    db.session.commit()
    try:
        cert = pki.reserve_signature(doc.client_id)
    except ApiError as err:
        doc.status, doc.error_code, doc.error_message = DocumentStatus.FAILED, err.code, err.message
        audit.record("agreement.seal", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                     result="failure", details={"error": err.code}, actor_type="system")
        db.session.commit()
        _notice(doc, _sender_contact(doc), f"Could not complete: {doc.title}", "The document could not be sealed",
                [f"Everyone acted on \"{doc.title}\" but sealing failed: {err.message}"])
        return
    try:
        now = utcnow()
        doc.completed_at = now
        from . import fields as fieldsvc
        from ..models import Field

        with_fields = {fid for (fid,) in db.session.query(Field.recipient_id).filter(
            Field.document_id == doc.id, Field.type == "signature").distinct()}
        blocks = []
        for r in doc.recipients:
            if r.status not in ("signed", "approved"):
                continue
            blocks.append({"name": r.name, "email": r.email, "role": r.role, "at": r.acted_at,
                           "image": storage.load(r.signature_key) if r.signature_key else None,
                           "text": r.signature_text, "ref": r.token[:8], "placement": r.placement,
                           "on_page": r.id in with_fields, "title": r.signer_title,
                           "stamp": storage.load(r.stamp_key) if r.stamp_key else None})
        stamp_list = fieldsvc.stamps(doc)
        verify_url = public_url(f"/v/{doc.verify_token}")
        audit.record("agreement.completed", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                     actor_type="system", details={"signers": len(blocks)})
        from . import ltv
        from .pdf_text import document_language, t

        lang = document_language(doc)
        note = t("Long-term validation: trusted timestamp, certificate chain and revocation data are embedded.", lang) \
            if ltv.level() == "LTA" and ltv.timestamper() is not None else None
        base_pdf, flattened = pdf_tools.flatten_signatures(storage.load(doc.original_key))
        if flattened:
            opts = dict(doc.options or {})
            opts["flattened_signatures"] = flattened
            doc.options = opts
            audit.record("agreement.existing_signatures_flattened", object_type="document", object_id=doc.public_id,
                         client_id=doc.client_id, actor_type="system", details={"count": flattened})
        assembled = agreement_pdf.assemble(
            base_pdf, title=doc.title, document_id=doc.public_id, verify_url=verify_url,
            brand_color=doc.client.brand_color, blocks=blocks, initials=bool(doc.options.get("initials")),
            audit=audit_data(doc, lang), stamps=stamp_list, lang=lang, footer_note=note)
        sealed_data = {"documentId": doc.public_id, "recipients": [
            {"name": r.name, "email": r.email, "role": r.role, "status": r.status, "ip": r.ip,
             "at": r.acted_at.isoformat() if r.acted_at else None} for r in doc.recipients]}
        import json

        assembled = pdf_tools.embed_metadata(assembled, {
            "/CaticsDocumentId": doc.public_id,
            "/CaticsSignatoryData": encrypt_bytes(json.dumps(sealed_data).encode()).decode(),
            "/CaticsVerifyUrl": verify_url,
        })
        signed, level = seal_pdf(assembled, reason=t("Agreement completed", lang), location=None,
                                 name=doc.client.name, timestamp=True)
        timestamped = level != "PAdES-B-B"
        signed_hash = sha256_hex(signed)
        from . import ltv

        ltv.record_level(doc, signed)
        doc.signed_key, doc.signed_sha256, doc.signed_at = storage.save(signed, "signed"), signed_hash, now
        doc.certificate_id, doc.timestamped, doc.status = cert.id, timestamped, DocumentStatus.SIGNED
        doc.page_count = pdf_tools.validate_pdf(signed, 10_000).page_count
        for r in doc.recipients:
            if r.status in ("signed", "approved"):
                db.session.add(SignatureEvent(
                    document_id=doc.id, signatory_id=doc.signatory_id, certificate_serial=cert.serial_number,
                    original_sha256=doc.original_sha256, signed_sha256=signed_hash,
                    signature_level=level, signed_at=r.acted_at,
                    timestamp_info={"tsa": ltv.tsa_url()} if timestamped else None,
                    consent={"recipient": r.email, "role": r.role, "method": r.signature_type,
                             "auth": r.auth_method, "ip": r.ip, "userAgent": r.user_agent,
                             "viewedAt": r.viewed_at.isoformat() if r.viewed_at else None}))
        for r in doc.recipients:
            if r.role == "cc" and r.status == "waiting":
                r.status = "copied"
        pki.record_signed(cert.id)
        audit.record("document.signed", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                     actor_type="system", details={"certificate": cert.serial_number, "sha256": signed_hash, "level": level})
        db.session.commit()
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.exception("finalize failed for %s", doc.public_id)
        pki.release_signature(cert.id, doc.client_id)
        doc = db.session.get(Document, doc.id)
        doc.status, doc.error_code = DocumentStatus.FAILED, "SIGNING_FAILED"
        doc.error_message = f"{type(exc).__name__}: {exc}"[:500]
        db.session.commit()
        from . import alerts

        alerts.raise_alert(f"seal_failed:{doc.public_id}:{utcnow():%Y%m%d%H%M}", "critical",
                           f"Document “{doc.title}” was signed by everyone but could not be sealed: "
                           f"{doc.error_message}. Open it and click Try sealing again once fixed.",
                           kind="seal_failed", client_id=doc.client_id)
        return

    db.session.refresh(cert)
    pki.check_alerts(cert)
    prefs = doc.client.notifications
    everyone = [(r.email, r.name) for r in doc.recipients if r.status in ("signed", "approved", "copied")]
    if prefs["completed_copy"]:
        for r in doc.recipients:
            if (r.email, r.name) in everyone:
                _notice(doc, [(r.email, r.name)], f"Completed: {doc.title}", "All parties have signed",
                        [f'"{doc.title}" is complete. Download your copy, sealed by {doc.client.name}.'],
                        url=public_url(f"/s/{r.token}/download"), button="Download signed document",
                        kind="completed", attach_signed=prefs["attach_pdf"])
                from . import sms

                sms.notify_recipient(doc, r, "completed", url=public_url(f"/s/{r.token}/download"))
    _notice(doc, _sender_contact(doc), f"Completed: {doc.title}", "Your agreement is complete",
            [f'Everyone signed "{doc.title}".'], url=public_url(f"/documents/{doc.public_id}"),
            button="Open in the console", kind="completed", attach_signed=prefs["attach_pdf"])
    db.session.commit()
    jobs.submit(webhooks.send, doc.id, "document.signed")
    if doc.deposit_target_id:
        deposit.schedule(doc.id)
    from . import gdrive

    if gdrive.wants_drive(doc):
        jobs.submit(gdrive.save_signed, doc.id)


def audit_report_pdf(doc: Document, lang: str | None = None) -> bytes:
    from .pdf_text import document_language

    lang = lang or document_language(doc)
    return agreement_pdf.standalone_report(
        brand_color=doc.client.brand_color, title=doc.title or doc.external_reference, document_id=doc.public_id,
        verify_url=public_url(f"/v/{doc.verify_token}"), audit=audit_data(doc, lang), lang=lang)

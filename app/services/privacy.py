"""Personal data: export, erasure and retention.

* Export – a ZIP with everything held about an e-mail address in one organisation (or across
  all of them for the public "Your data" page): the documents the person took part in, what
  they did and when, the copies of finished documents they signed, and messages sent to them.
* Erasure – a request goes to the organisation, which may erase at once, put it on hold with
  a reason (e.g. a contract that must be kept by law) or reject it. Open requests are carried
  out automatically when the grace period ends. Erasing replaces names, e-mail addresses,
  phone numbers, IP addresses, signatures and typed values with placeholders. Signed PDFs are
  kept unless the organisation chooses to delete them: they are the legal record and cannot
  be edited without breaking the signature. The audit log keeps its entries (it is
  tamper-evident and itself a legal record).
* Retention – an organisation can delete finished documents N days after completion.
"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import timedelta

from flask import current_app
from sqlalchemy import func

from .. import audit, storage
from ..extensions import db
from ..models import (
    AuditLog,
    Client,
    Contact,
    DataRequest,
    Document,
    DocumentStatus,
    EmailMessage,
    Field,
    Recipient,
    Signatory,
    SmsMessage,
    User,
    utcnow,
)

FINISHED = (DocumentStatus.SIGNED, DocumentStatus.DEPOSITED, DocumentStatus.DEPOSIT_FAILED, DocumentStatus.DECLINED,
            DocumentStatus.EXPIRED, DocumentStatus.CANCELLED, DocumentStatus.FAILED)
IN_PROGRESS = (DocumentStatus.OUT_FOR_SIGNATURE, DocumentStatus.SCHEDULED, DocumentStatus.AWAITING,
               DocumentStatus.RECEIVED)
ERASED_NAME = "Erased person"


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def placeholder_email(kind: str, ident: int) -> str:
    return f"erased-{kind}{ident}@erased.invalid"


# --------------------------------------------------------------------------- finding data
def recipients_for(email: str, client_id: int | None = None) -> list[Recipient]:
    q = db.session.query(Recipient).join(Document).filter(func.lower(Recipient.email) == _norm(email))
    if client_id is not None:
        q = q.filter(Document.client_id == client_id)
    return q.order_by(Recipient.id).all()


def signatories_for(email: str, client_id: int | None = None) -> list[Signatory]:
    """API signatories (e-mail stored encrypted, so it is compared after decryption)."""
    q = db.session.query(Signatory)
    if client_id is not None:
        q = q.filter(Signatory.client_id == client_id)
    return [s for s in q if _norm(s.email or "") == _norm(email)]


def organisations_for(email: str) -> list[Client]:
    ids = {r.document.client_id for r in recipients_for(email)} | {s.client_id for s in signatories_for(email)}
    ids |= {c.client_id for c in db.session.query(Contact).filter(func.lower(Contact.email) == _norm(email))}
    user = db.session.query(User).filter(func.lower(User.email) == _norm(email)).one_or_none()
    if user is not None and user.client_id:
        ids.add(user.client_id)
    return db.session.query(Client).filter(Client.id.in_(ids)).order_by(Client.is_main.desc(), Client.name).all() if ids else []


def summary(email: str, client_id: int | None = None) -> dict:
    recips = recipients_for(email, client_id)
    sigs = signatories_for(email, client_id)
    contacts = db.session.query(Contact).filter(func.lower(Contact.email) == _norm(email))
    if client_id is not None:
        contacts = contacts.filter(Contact.client_id == client_id)
    docs = {r.document_id for r in recips}
    docs |= {d.id for s in sigs for d in db.session.query(Document.id).filter_by(signatory_id=s.id)}
    in_progress = db.session.query(Document).filter(Document.id.in_(docs), Document.status.in_(IN_PROGRESS)).count() \
        if docs else 0
    emails = db.session.query(EmailMessage).filter(func.lower(EmailMessage.to_email) == _norm(email))
    if client_id is not None:
        emails = emails.filter(EmailMessage.client_id == client_id)
    return {"documents": len(docs), "inProgress": in_progress, "recipientEntries": len(recips),
            "apiSignatories": len(sigs), "contacts": contacts.count(), "emails": emails.count()}


# --------------------------------------------------------------------------- export
def _iso(dt):
    return dt.isoformat() if dt else None


def export_zip(email: str, client_id: int | None = None, *, include_pdfs: bool = True,
               user: User | None = None) -> bytes:
    """Everything held about `email` (limited to one organisation when client_id is set)."""
    data: dict = {"exportedAt": utcnow().isoformat(), "email": email, "platform": "CATICS-SIGN",
                  "organisation": None, "documents": [], "apiSignatures": [], "contacts": [], "messages": [],
                  "account": None, "activity": []}
    if client_id is not None:
        org = db.session.get(Client, client_id)
        data["organisation"] = org.name if org else None
    files: list[tuple[str, bytes]] = []
    seen_pdf = set()

    for r in recipients_for(email, client_id):
        d = r.document
        fields = db.session.query(Field).filter_by(recipient_id=r.id).all()
        data["documents"].append({
            "document": d.title, "documentId": d.public_id, "organisation": d.client.name,
            "status": d.status, "yourRole": r.role_name or r.role, "yourStatus": r.status,
            "name": r.name, "email": r.email, "phone": r.phone, "language": r.language,
            "sentAt": _iso(r.sent_at), "viewedAt": _iso(r.viewed_at), "actedAt": _iso(r.acted_at),
            "ipAddress": r.ip, "browser": r.user_agent, "identityCheck": r.auth_method,
            "signatureType": r.signature_type, "typedSignature": r.signature_text,
            "declineReason": r.decline_reason,
            "fieldsYouFilled": [{"type": f.type, "label": f.label, "value": f.value, "filledAt": _iso(f.filled_at)}
                                for f in fields if f.value],
        })
        if include_pdfs and d.signed_key and d.purged_at is None and r.status in ("signed", "approved", "copied") \
                and d.id not in seen_pdf:
            try:
                files.append((f"documents/{_safe(d.title)}-{d.public_id[:8]}.pdf", storage.load(d.signed_key)))
                seen_pdf.add(d.id)
            except Exception:  # noqa: BLE001
                pass

    for s in signatories_for(email, client_id):
        for d in db.session.query(Document).filter_by(signatory_id=s.id):
            if d.workflow == "agreement":
                continue
            data["apiSignatures"].append({
                "document": d.title, "documentId": d.public_id, "organisation": d.client.name,
                "reference": d.external_reference, "status": d.status, "signedAt": _iso(d.signed_at),
                "fullName": s.full_name, "idNumber": s.id_number, "phone": s.phone, "email": s.email,
                "consent": (d.options or {}).get("consent"),
            })
            if include_pdfs and d.signed_key and d.purged_at is None and d.id not in seen_pdf:
                try:
                    files.append((f"documents/{_safe(d.title or d.external_reference)}-{d.public_id[:8]}.pdf",
                                  storage.load(d.signed_key)))
                    seen_pdf.add(d.id)
                except Exception:  # noqa: BLE001
                    pass

    contacts = db.session.query(Contact).filter(func.lower(Contact.email) == _norm(email))
    if client_id is not None:
        contacts = contacts.filter(Contact.client_id == client_id)
    for c in contacts:
        data["contacts"].append({"organisation": db.session.get(Client, c.client_id).name, "name": c.name,
                                 "email": c.email, "phone": c.phone, "company": c.company, "notes": c.notes,
                                 "addedAt": _iso(c.created_at)})

    msgs = db.session.query(EmailMessage).filter(func.lower(EmailMessage.to_email) == _norm(email))
    if client_id is not None:
        msgs = msgs.filter(EmailMessage.client_id == client_id)
    for m in msgs.order_by(EmailMessage.id).limit(2000):
        data["messages"].append({"channel": "email", "subject": m.subject, "sentAt": _iso(m.sent_at or m.created_at),
                                 "status": m.status, "text": m.body_text})

    if user is not None:
        data["account"] = {"name": user.name, "email": user.email, "role": user.role,
                           "organisation": user.client.name if user.client else None,
                           "language": user.language, "twoStepVerification": bool(user.totp_enabled),
                           "createdAt": _iso(getattr(user, "created_at", None)),
                           "lastLogin": _iso(getattr(user, "last_login_at", None))}
        sent = db.session.query(Document).filter_by(sender_user_id=user.id).order_by(Document.id)
        data["account"]["documentsSent"] = [{"document": d.title, "documentId": d.public_id, "status": d.status,
                                             "createdAt": _iso(d.created_at)} for d in sent.limit(5000)]
        acts = db.session.query(AuditLog).filter(AuditLog.actor_type == "user",
                                                 AuditLog.actor_id == str(user.id)).order_by(AuditLog.id.desc())
        data["activity"] = [{"at": _iso(a.created_at), "action": a.action, "object": a.object_id, "ip": a.ip, "result": a.result} for a in acts.limit(5000)]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("your-data.json", json.dumps(data, indent=2, ensure_ascii=False, default=str))
        z.writestr("README.txt", _readme(data))
        for name, content in files:
            z.writestr(name, content)
    return buf.getvalue()


def _safe(title: str | None) -> str:
    return "".join(ch for ch in (title or "document") if ch.isalnum() or ch in " -_")[:60].strip() or "document"


def _readme(data: dict) -> str:
    return (
        "Your personal data held by CATICS-SIGN\n"
        "=====================================\n\n"
        f"E-mail address: {data['email']}\n"
        f"Exported: {data['exportedAt']}\n"
        + (f"Organisation: {data['organisation']}\n" if data["organisation"] else "")
        + "\n"
        f"your-data.json  – all details, in a machine-readable format\n"
        f"  documents      – {len(data['documents'])} document(s) you were asked to sign, approve or receive\n"
        f"  apiSignatures  – {len(data['apiSignatures'])} document(s) signed for you through an organisation's system\n"
        f"  contacts       – {len(data['contacts'])} address-book entr(y/ies) about you\n"
        f"  messages       – {len(data['messages'])} e-mail(s) sent to you\n"
        "documents/      – copies of the finished documents you signed\n\n"
        "Each organisation is responsible for the data it holds about you. To correct or erase it, use the\n"
        "'Your data' page of the platform or contact the organisation.\n"
    )


# --------------------------------------------------------------------------- erasure requests
def create_requests(email: str, *, client_ids: list[int], reason: str | None, name: str | None = None,
                    lang: str | None = None, user: User | None = None) -> list[DataRequest]:
    grace = int(current_app.config.get("ERASURE_GRACE_DAYS", 30))
    out = []
    for cid in client_ids:
        existing = db.session.query(DataRequest).filter(
            func.lower(DataRequest.email) == _norm(email), DataRequest.client_id == cid,
            DataRequest.kind == "erasure", DataRequest.status.in_(["open", "on_hold"])).first()
        if existing is not None:
            out.append(existing)
            continue
        req = DataRequest(kind="erasure", subject_type="user" if user else "recipient", email=_norm(email),
                          name=name, user_id=user.id if user else None, client_id=cid, reason=(reason or "")[:2000] or None,
                          language=lang, due_at=utcnow() + timedelta(days=grace))
        db.session.add(req)
        db.session.flush()
        audit.record("privacy.erasure_requested", object_type="data_request", object_id=req.public_id,
                     client_id=cid, actor_type="user" if user else "public",
                     details={"subject": "user" if user else "recipient"})
        out.append(req)
    db.session.commit()
    for req in out:
        _notify_org(req)
        _raise_request_alert(req)
    return out


def close_alert(req: DataRequest) -> None:
    """The request was handled: its alert no longer needs attention."""
    from ..models import Alert

    db.session.query(Alert).filter(Alert.dedupe_key.in_([f"account_deletion:{req.public_id}",
                                                         f"erasure_request:{req.public_id}"])) \
        .update({"acknowledged": True}, synchronize_session=False)


def _raise_request_alert(req: DataRequest) -> None:
    """Show the request under Alerts (and e-mail the platform's alert recipients for accounts)."""
    from . import alerts

    base = current_app.config["PUBLIC_BASE_URL"]
    org = req.client.name if req.client else "the platform"
    who = f"{req.name} ({req.email})" if req.name else req.email
    if req.subject_type == "user":
        message = (f"Account deletion requested by {who} ({org}). It will be carried out on "
                   f"{req.due_at:%d %b %Y} unless an administrator puts it on hold.")
        kind, platform = "account_deletion", True
    else:
        message = (f"Personal data erasure requested by {who} for {org}. It will be carried out on "
                   f"{req.due_at:%d %b %Y} unless an administrator puts it on hold.")
        kind, platform = "erasure_request", False
    alerts.raise_alert(f"{kind}:{req.public_id}", "warning", message, kind=kind, client_id=req.client_id,
                       platform=platform, link=f"{base}/settings/data-requests/{req.public_id}")


def _notify_org(req: DataRequest) -> None:
    from . import mailer

    base = current_app.config["PUBLIC_BASE_URL"]
    admins = db.session.query(User).filter_by(client_id=req.client_id, role="org_admin", active=True).all() \
        if req.client_id else []
    if not admins:
        admins = db.session.query(User).filter_by(role="superadmin", active=True).all()
    for a in admins:
        mailer.send(to_email=a.email, to_name=a.name, subject="Personal data erasure request", template="notice",
                    kind="privacy", client=req.client, lang=a.language,
                    heading="Someone asked to erase their personal data",
                    paragraphs=[f"{req.email} asked {req.client.name if req.client else 'the platform'} to erase their "
                                "personal data.",
                                f"It will be erased automatically on {req.due_at:%d %b %Y} unless you put the request "
                                "on hold (for example, because a signed contract must be kept by law) or reject it."],
                    url=f"{base}/settings/data-requests/{req.public_id}", button="Review the request")


def notify_person(req: DataRequest, event: str) -> None:
    from . import mailer

    org = req.client.name if req.client else "CATICS-SIGN"
    texts = {
        "received": ("Your erasure request was received",
                     [f"{org} received your request to erase your personal data.",
                      f"Unless they have to keep it by law, it will be erased by {req.due_at:%d %b %Y}. "
                      "We will e-mail you when it is done."]),
        "completed": ("Your personal data was erased",
                      [f"{org} erased your personal data on {utcnow():%d %b %Y}.",
                       "Signed documents that must be kept by law are kept, without your contact details in our "
                       "records." if not req.delete_documents else "The documents you took part in were deleted."]),
        "on_hold": ("Your erasure request is on hold",
                    [f"{org} cannot erase your personal data yet.", f"Reason: {req.admin_note or '—'}"]),
        "rejected": ("Your erasure request was declined",
                     [f"{org} declined your request to erase your personal data.", f"Reason: {req.admin_note or '—'}"]),
    }
    heading, paragraphs = texts[event]
    if req.client and req.client.privacy_contact:
        paragraphs = paragraphs + [f"Questions: {req.client.privacy_contact}"]
    to = req.email if "@erased.invalid" not in req.email else None
    if to:
        mailer.send(to_email=to, to_name=req.name, subject=heading, template="notice", kind="privacy",
                    client=req.client, lang=req.language, heading=heading, paragraphs=paragraphs)
        db.session.commit()


def erase(req: DataRequest, by: User | None = None) -> dict:
    """Carry out an erasure request. Returns counts of what was changed."""
    email, cid = req.email, req.client_id
    counts = {"recipients": 0, "signatories": 0, "contacts": 0, "emails": 0, "sms": 0, "fields": 0,
              "documentsDeleted": 0, "agreementsRecalled": 0, "account": False}
    phones = set()
    for r in recipients_for(email, cid):
        d = r.document
        if d.status in IN_PROGRESS and r.status not in ("signed", "approved", "declined"):
            from . import agreements

            try:
                agreements.cancel(d, "A recipient asked for their personal data to be erased.", by="system")
                counts["agreementsRecalled"] += 1
            except Exception:  # noqa: BLE001
                db.session.rollback()
        if r.phone:
            phones.add(r.phone)
        if r.signature_key:
            try:
                storage.delete(r.signature_key)
            except Exception:  # noqa: BLE001
                pass
        r.name, r.email, r.phone = ERASED_NAME, placeholder_email("r", r.id), None
        r.ip = r.user_agent = r.signature_text = r.signature_key = r.decline_reason = None
        r.otp = None
        for f in db.session.query(Field).filter_by(recipient_id=r.id):
            if f.value:
                f.value = None
                counts["fields"] += 1
        counts["recipients"] += 1
        if req.delete_documents and d.status in FINISHED:
            counts["documentsDeleted"] += purge_document(d, commit=False)
    for s in signatories_for(email, cid):
        if s.phone:
            phones.add(s.phone)
        s.full_name, s.email, s.phone, s.id_number = ERASED_NAME, None, None, None
        s.external_id = f"erased-{s.id}"
        counts["signatories"] += 1
        if req.delete_documents:
            for d in db.session.query(Document).filter_by(signatory_id=s.id):
                if d.status in FINISHED:
                    counts["documentsDeleted"] += purge_document(d, commit=False)
    contacts = db.session.query(Contact).filter(func.lower(Contact.email) == _norm(email))
    if cid is not None:
        contacts = contacts.filter(Contact.client_id == cid)
    for c in contacts:
        db.session.delete(c)
        counts["contacts"] += 1
    msgs = db.session.query(EmailMessage).filter(func.lower(EmailMessage.to_email) == _norm(email))
    if cid is not None:
        msgs = msgs.filter(EmailMessage.client_id == cid)
    for m in msgs:
        m.to_email, m.to_name = placeholder_email("m", m.id), None
        m.body_text = m.body_html = "[erased]"
        counts["emails"] += 1
    for phone in phones:
        q = db.session.query(SmsMessage).filter(SmsMessage.to_phone == phone)
        if cid is not None:
            q = q.filter(SmsMessage.client_id == cid)
        for m in q:
            m.to_phone, m.body = "erased", "[erased]"
            counts["sms"] += 1
    if req.subject_type == "user" and req.user_id:
        u = db.session.get(User, req.user_id)
        if u is not None:
            u.active = False
            u.name, u.email = ERASED_NAME, placeholder_email("u", u.id)
            u.totp_secret, u.totp_enabled, u.recovery_codes = None, False, None
            u.set_password(__import__("secrets").token_urlsafe(32))
            counts["account"] = True
    req.status, req.completed_at, req.result = "completed", utcnow(), counts
    close_alert(req)
    req.handled_by_id = by.id if by else req.handled_by_id
    audit.record("privacy.erased", object_type="data_request", object_id=req.public_id, client_id=cid,
                 actor_type="user" if by else "system", details=counts)
    db.session.commit()
    notify_person(req, "completed")  # to the address the person used, once
    req.email, req.name = placeholder_email("q", req.id), None  # the request keeps no contact details
    db.session.commit()
    return counts


def purge_document(d: Document, commit: bool = True) -> int:
    """Delete a document's files (original, signed, signature images); keep a tombstone row."""
    if d.purged_at is not None:
        return 0
    for key in (d.original_key, d.signed_key):
        if key:
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001
                pass
    for r in d.recipients:
        if r.signature_key:
            try:
                storage.delete(r.signature_key)
            except Exception:  # noqa: BLE001
                pass
            r.signature_key = None
    d.original_key = d.signed_key = None
    d.purged_at = utcnow()
    audit.record("document.purged", object_type="document", object_id=d.public_id, client_id=d.client_id,
                 actor_type="system")
    if commit:
        db.session.commit()
    return 1


# --------------------------------------------------------------------------- scheduler
def run_due() -> int:
    """Erase open requests whose grace period ended, and apply retention rules."""
    done = 0
    due = db.session.query(DataRequest).filter(DataRequest.kind == "erasure", DataRequest.status == "open",
                                               DataRequest.due_at <= utcnow()).limit(20).all()
    for req in due:
        try:
            erase(req)
            done += 1
        except Exception:  # noqa: BLE001
            db.session.rollback()
            current_app.logger.exception("erasure %s failed", req.public_id)
    done += apply_retention()
    return done


def apply_retention(limit: int = 200) -> int:
    n = 0
    for org in db.session.query(Client).filter(Client.retention_days.isnot(None), Client.retention_days > 0):
        cutoff = utcnow() - timedelta(days=org.retention_days)
        docs = db.session.query(Document).filter(
            Document.client_id == org.id, Document.purged_at.is_(None), Document.status.in_(FINISHED),
            func.coalesce(Document.completed_at, Document.cancelled_at, Document.signed_at, Document.created_at)
            < cutoff).limit(limit - n).all()
        for d in docs:
            n += purge_document(d, commit=False)
            for r in d.recipients:
                r.ip = r.user_agent = None
        db.session.commit()
        if n >= limit:
            break
    return n

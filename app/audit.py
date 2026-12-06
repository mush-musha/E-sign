"""Hash-chained audit log. Each entry's hash covers the previous entry's hash,
so deleting or editing any row breaks the chain (NFR-AUD-02)."""
import hashlib
import json
from datetime import timezone

from flask import has_request_context, request
from flask_login import current_user
from sqlalchemy import text

from .extensions import db
from .models import AuditLog, utcnow

GENESIS = "0" * 64


def _entry_hash(prev_hash: str, entry: AuditLog) -> str:
    payload = json.dumps(
        {
            "prev": prev_hash,
            "at": _utc(entry.created_at).isoformat(timespec="microseconds"),
            "actor": [entry.actor_type, entry.actor_id, entry.actor_label],
            "action": entry.action,
            "object": [entry.object_type, entry.object_id],
            "result": entry.result,
            "ip": entry.ip,
            "details": entry.details,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _utc(dt):
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def record(
    action: str,
    *,
    object_type: str | None = None,
    object_id: str | int | None = None,
    result: str = "success",
    details: dict | None = None,
    actor_type: str | None = None,
    actor_id: str | int | None = None,
    actor_label: str | None = None,
    client_id: int | None = None,
    commit: bool = False,
) -> AuditLog:
    ip = None
    if client_id is None:
        client_id = _infer_client(object_type, object_id)
    if has_request_context():
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip() or None
        if actor_type is None:
            api_client = getattr(request, "api_client", None)
            if api_client is not None:
                actor_type, actor_id, actor_label = "client", api_client.id, api_client.code
                client_id = client_id or api_client.id
            elif current_user and getattr(current_user, "is_authenticated", False):
                actor_type, actor_id, actor_label = "user", current_user.id, current_user.email
                client_id = client_id or current_user.client_id
            else:
                actor_type = "public"
    actor_type = actor_type or "system"

    if db.engine.dialect.name == "postgresql":
        # Serialise writers so the chain never forks.
        db.session.execute(text("SELECT pg_advisory_xact_lock(724001)"))
    last = db.session.query(AuditLog.hash).order_by(AuditLog.id.desc()).limit(1).scalar()
    prev = last or GENESIS

    entry = AuditLog(
        created_at=utcnow(),
        client_id=client_id,
        actor_type=actor_type,
        actor_id=str(actor_id) if actor_id is not None else None,
        actor_label=actor_label,
        action=action,
        object_type=object_type,
        object_id=str(object_id) if object_id is not None else None,
        result=result,
        ip=ip,
        details=details or {},
        prev_hash=prev,
    )
    entry.hash = _entry_hash(prev, entry)
    db.session.add(entry)
    if commit:
        db.session.commit()
    return entry


def _infer_client(object_type, object_id):
    """Attach events about a document or organisation to its organisation."""
    if object_id is None:
        return None
    if object_type == "document":
        from .models import Document

        return db.session.query(Document.client_id).filter_by(public_id=str(object_id)).scalar()
    if object_type in ("client", "organisation"):
        try:
            return int(object_id)
        except (TypeError, ValueError):
            return None
    return None


def verify_chain() -> tuple[bool, int | None, int]:
    """Return (ok, first_broken_id, entries_checked)."""
    prev = GENESIS
    count = 0
    for entry in db.session.query(AuditLog).order_by(AuditLog.id).yield_per(500):
        count += 1
        if entry.prev_hash != prev or _entry_hash(prev, entry) != entry.hash:
            return False, entry.id, count
        prev = entry.hash
    return True, None, count

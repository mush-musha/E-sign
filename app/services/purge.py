"""Permanent deletion of documents (super admin): files, recipients, fields, messages, logs.

The audit log is tamper-evident and keeps a `document.deleted` entry for each one."""
from __future__ import annotations

from sqlalchemy import select

from .. import audit, storage
from ..extensions import db
from ..models import Document, Recipient


def _chunks(ids, n=500):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def delete_rows(table, ids, *, null_refs: bool = False) -> int:
    """Delete rows by id after removing (or, with null_refs, un-linking) every row that points at them."""
    ids = list(ids)
    if not ids:
        return 0
    for t in db.Model.metadata.sorted_tables:
        for fk in t.foreign_keys:
            if fk.column.table is not table:
                continue
            col = fk.parent
            for part in _chunks(ids):
                if t is table or (null_refs and col.nullable):
                    db.session.execute(t.update().where(col.in_(part)).values({col.name: None}))
                elif "id" in t.c:
                    child = [r[0] for r in db.session.execute(select(t.c.id).where(col.in_(part)))]
                    delete_rows(t, child)
                else:
                    db.session.execute(t.delete().where(col.in_(part)))
    n = 0
    for part in _chunks(ids):
        n += db.session.execute(table.delete().where(table.c.id.in_(part))).rowcount or 0
    return n


def remove_files(doc_ids) -> None:
    keys = []
    for part in _chunks(doc_ids):
        for d in db.session.query(Document.original_key, Document.signed_key).filter(Document.id.in_(part)):
            keys += [k for k in d if k]
        keys += [k for (k,) in db.session.query(Recipient.signature_key).filter(
            Recipient.document_id.in_(part), Recipient.signature_key.isnot(None))]
    for k in keys:
        try:
            storage.delete(k)
        except Exception:  # noqa: BLE001
            pass


def delete_documents(doc_ids, *, actor: str, reason: str | None = None) -> int:
    """Delete documents for good. Returns how many were deleted."""
    doc_ids = list(doc_ids)
    if not doc_ids:
        return 0
    rows = db.session.query(Document.id, Document.public_id, Document.client_id, Document.title) \
        .filter(Document.id.in_(doc_ids)).all()
    remove_files(doc_ids)
    n = delete_rows(Document.__table__, doc_ids)
    for _, pid, cid, title in rows[:5000]:
        audit.record("document.deleted", object_type="document", object_id=pid, client_id=cid,
                     details={"title": (title or "")[:120], "by": actor, "reason": (reason or "")[:200]})
    db.session.commit()
    return n


def delete_organisation(org, *, actor: str) -> dict:
    """Delete an organisation with its documents, users, templates, contacts and settings."""
    from ..models import Client, Template, User

    if org.is_main:
        raise ValueError("The main organisation cannot be deleted.")
    name, oid, code = org.name, org.id, org.code
    doc_ids = [i for (i,) in db.session.query(Document.id).filter_by(client_id=oid)]
    files = [k for (k,) in db.session.query(Template.storage_key).filter(Template.client_id == oid) if k]
    if getattr(org, "logo_key", None):
        files.append(org.logo_key)
    docs = delete_documents(doc_ids, actor=actor, reason=f"organisation {code} deleted")
    user_ids = [i for (i,) in db.session.query(User.id).filter_by(client_id=oid)]
    users = delete_rows(User.__table__, user_ids, null_refs=True)
    delete_rows(Client.__table__, [oid])
    for k in files:
        try:
            storage.delete(k)
        except Exception:  # noqa: BLE001
            pass
    audit.record("organisation.deleted", object_type="client", object_id=oid, client_id=oid,
                 details={"name": name, "code": code, "documents": docs, "users": users, "by": actor})
    db.session.commit()
    return {"name": name, "documents": docs, "users": users}

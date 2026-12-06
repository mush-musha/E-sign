"""Remove the demo data created by `flask seed-demo` (SEED_DEMO=true).

Removed: the documents the seeder created (with their files, recipients, fields, messages and
deposit logs), the demo users (…@demo.example, …@atlb.example, …@telco.example, the Kara
registration), demo contacts, the demo "Subscription contract" template, and every demo
organisation that has nothing else left in it. Anything you created yourself – documents you
sent, users you added, settings – stays; a demo organisation you used for real documents is
kept with those documents. The audit log is tamper-evident and keeps its entries.
"""
from __future__ import annotations

from sqlalchemy import func, or_, select

from .. import audit, storage
from ..extensions import db
from ..models import Client, Contact, Document, Recipient, Setting, Template, User

DEMO_CODES = ("DEMO", "ATLB", "TELCO", "KARA")
DEMO_DOMAINS = ("@demo.example", "@atlb.example", "@telco.example", "@kara.example")


from .purge import delete_rows as _delete_rows, remove_files as _remove_files  # noqa: E402


def _demo_orgs() -> list[Client]:
    """Demo organisations: the seeded codes, and organisations registered with a demo address (Kara)."""
    fake = or_(*[func.lower(Client.contact_email).like(f"%{d}") for d in DEMO_DOMAINS])
    return db.session.query(Client).filter(or_(Client.code.in_(DEMO_CODES), fake),
                                           Client.is_main.isnot(True)).all()


def preview() -> dict:
    """What would be removed (for the confirmation screen)."""
    orgs = _demo_orgs()
    org_ids = [o.id for o in orgs]
    users = _demo_users()
    docs = _demo_documents(org_ids, [u.id for u in users])
    kept = (db.session.query(func.count(Document.id)).filter(Document.client_id.in_(org_ids),
                                                             ~Document.id.in_(docs or [0])).scalar() if org_ids else 0)
    return {"organisations": [o.name for o in orgs], "documents": len(docs), "users": len(users),
            "keptDocuments": kept or 0, "removed": Setting.get("demo_removed") == "1"}


def _demo_users() -> list[User]:
    cond = or_(*[func.lower(User.email).like(f"%{d}") for d in DEMO_DOMAINS])
    return db.session.query(User).filter(cond).all()


def _demo_documents(org_ids, user_ids) -> list[int]:
    if not org_ids:
        return []
    q = db.session.query(Document.id).filter(Document.client_id.in_(org_ids)).filter(or_(
        Document.idempotency_key.like("seed-%"),
        Document.sender_user_id.in_(user_ids or [0])))
    return [i for (i,) in q]


def remove(actor: str = "system") -> dict:
    """Remove the demo data. Safe to run more than once."""
    orgs = _demo_orgs()
    org_ids = [o.id for o in orgs]
    users = _demo_users()
    user_ids = [u.id for u in users]
    docs = _demo_documents(org_ids, user_ids)
    _remove_files(docs)
    out = {"documents": _delete_rows(Document.__table__, docs)}

    # demo contacts (fake addresses) and signatories no longer used
    if org_ids:
        fake = or_(Contact.email.like("%@example.com"), Contact.email.like("%.example"))
        out["contacts"] = db.session.query(Contact).filter(Contact.client_id.in_(org_ids), fake) \
            .delete(synchronize_session=False)
        from ..models import Signatory

        unused = [i for (i,) in db.session.query(Signatory.id).filter(
            Signatory.client_id.in_(org_ids), ~Signatory.id.in_(select(Document.signatory_id)))]
        _delete_rows(Signatory.__table__, unused)

    out["users"] = _delete_rows(User.__table__, user_ids, null_refs=True)

    # demo organisations with nothing of yours left in them
    removed, kept = [], []
    for o in orgs:
        has_docs = db.session.query(Document.id).filter_by(client_id=o.id).first() is not None
        has_users = db.session.query(User.id).filter_by(client_id=o.id).first() is not None
        if has_docs or has_users:
            kept.append(o.name)
            continue
        name = o.name
        _delete_rows(Client.__table__, [o.id])
        removed.append(name)
    out["organisations"], out["keptOrganisations"] = removed, kept

    # the shared demo template, unless something still uses it
    tpl = db.session.query(Template).filter_by(code="SUBSCRIPTION", client_id=None).first()
    if tpl is not None:
        used = db.session.query(Document.id).filter_by(template_id=tpl.id).first() is not None
        if used:
            tpl.active = False
        else:
            key = tpl.storage_key
            _delete_rows(Template.__table__, [tpl.id], null_refs=True)
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001
                pass
        out["template"] = "hidden" if used else "removed"
    Setting.put("demo_removed", "1")  # SEED_DEMO=true will not create it again
    audit.record("platform.demo_removed", details={**out, "by": actor})
    db.session.commit()
    return out

"""Home: what needs attention now (Zoho Sign style) – documents waiting for me, waiting for others,
expiring soon, drafts and recent activity."""
from __future__ import annotations

from datetime import timedelta

from flask import render_template
from flask_login import current_user
from sqlalchemy import func

from ..extensions import db
from ..models import AuditLog, Document, DocumentStatus, Recipient, utcnow
from . import READERS, bp, roles_required, scope


@bp.get("/home")
@roles_required(*READERS)
def home():
    now = utcnow()
    base = scope(db.session.query(Document), Document.client_id)
    me = current_user.email.lower()
    waiting_me = (db.session.query(Recipient).join(Document, Document.id == Recipient.document_id)
                  .filter(Recipient.email == me, Recipient.status.in_(["sent", "viewed"]),
                          Document.status == DocumentStatus.OUT_FOR_SIGNATURE)
                  .order_by(Recipient.sent_at.desc()).limit(8).all())
    mine = base.filter(Document.sender_user_id == current_user.id) if not current_user.is_admin else base
    waiting_others = mine.filter(Document.status == DocumentStatus.OUT_FOR_SIGNATURE)
    expiring = waiting_others.filter(Document.expires_at.isnot(None), Document.expires_at < now + timedelta(days=7))
    drafts = base.filter(Document.status == DocumentStatus.DRAFT, Document.sender_user_id == current_user.id)
    completed_30 = base.filter(Document.status.in_(DocumentStatus.SUCCESSFUL), Document.signed_at >= now - timedelta(days=30))
    cards = {
        "me": len(waiting_me),
        "others": waiting_others.count(),
        "expiring": expiring.count(),
        "completed": completed_30.count(),
        "drafts": drafts.count(),
    }
    recent_docs = (base.filter(Document.status != DocumentStatus.DRAFT, Document.workflow == "agreement")
                   .order_by(Document.created_at.desc()).limit(6).all())
    activity = (scope(db.session.query(AuditLog), AuditLog.client_id)
                .filter(AuditLog.object_type == "document", AuditLog.action.like("agreement.%"))
                .order_by(AuditLog.id.desc()).limit(10).all())
    titles = dict(db.session.query(Document.public_id, Document.title).filter(
        Document.public_id.in_([a.object_id for a in activity])).all()) if activity else {}
    week = scope(db.session.query(func.count(Document.id)), Document.client_id).filter(
        Document.created_at >= now - timedelta(days=7), Document.status != DocumentStatus.DRAFT).scalar()
    return render_template("web/home.html", waiting_me=waiting_me, cards=cards,
                           drafts=drafts.order_by(Document.created_at.desc()).limit(5).all(),
                           expiring=expiring.order_by(Document.expires_at).limit(5).all(),
                           recent=recent_docs, activity=activity, titles=titles, week=week)

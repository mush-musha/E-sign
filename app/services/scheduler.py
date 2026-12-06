"""Periodic housekeeping, run by `flask scheduler` (the worker container)."""
from __future__ import annotations

from datetime import timedelta

from ..extensions import db
from ..models import DepositLog, Document, DocumentStatus, EmailMessage, utcnow
from . import agreements, deposit, mailer


def tick() -> dict:
    scheduled = agreements.send_due_scheduled()
    expired = agreements.expire_overdue()
    reminded = agreements.run_due_reminders()

    # Signed documents whose deposit never started (e.g. the web worker restarted).
    cutoff = utcnow() - timedelta(minutes=5)
    stuck = [d.id for d in db.session.query(Document).filter(
        Document.status == DocumentStatus.SIGNED, Document.deposit_target_id.isnot(None),
        Document.signed_at < cutoff, ~Document.deposit_logs.any(DepositLog.id.isnot(None))).limit(50)]
    for doc_id in stuck:
        deposit.deposit_with_retries(doc_id)

    # E-mails and SMS that were not delivered yet: retried following Settings › Mail server › Delivery & retries.
    from . import delivery

    retry = [m.id for m in db.session.query(EmailMessage).filter(*delivery.due_filter(EmailMessage))
             .order_by(EmailMessage.id).limit(100)]
    delivered = sum(1 for mid in retry if mailer.deliver(mid, quick=False))

    from ..models import Setting, SmsMessage
    from . import sms

    texts = [m.id for m in db.session.query(SmsMessage).filter(*delivery.due_filter(SmsMessage, sms=True))
             .order_by(SmsMessage.id).limit(100)]
    for mid in texts:
        sms.deliver(mid, quick=False)
    Setting.put("worker_heartbeat", utcnow().isoformat())
    db.session.commit()

    from . import alerts, ltv

    new_alerts = alerts.run_checks()
    renewed = 0
    from .health import _age

    last = _age(Setting.get("ltv_last_run"))
    if last is None or last > timedelta(hours=24):
        Setting.put("ltv_last_run", utcnow().isoformat())
        db.session.commit()
        renewed = ltv.renew_due(limit=50)
    from . import bulk, privacy, ratelimit

    ratelimit.cleanup()

    privacy_done = privacy.run_due()
    bulk_rows = bulk.resume_stuck()
    return {"alerts": new_alerts, "ltv": renewed, "privacy": privacy_done, "bulk": bulk_rows,
            "scheduled": scheduled, "expired": expired, "reminded": reminded, "deposits": len(stuck), "emails": delivered}

"""Business-intelligence queries (URS 6.5)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import case, distinct, func

from ..extensions import db
from ..models import CHANNELS, Document, DocumentStatus, Signatory, Template

SIGNED_STATES = DocumentStatus.SUCCESSFUL


class Filters:
    def __init__(self, start: date | None = None, end: date | None = None, client_id: int | None = None,
                 channel: str | None = None, template_id: int | None = None, status: str | None = None):
        today = datetime.now(timezone.utc).date()
        self.end = end or today
        self.start = start or (self.end - timedelta(days=29))
        if self.start > self.end:
            self.start, self.end = self.end, self.start
        self.client_id = client_id
        self.channel = channel or None
        self.template_id = template_id
        self.status = status or None

    @property
    def start_dt(self) -> datetime:
        return datetime.combine(self.start, time.min, tzinfo=timezone.utc)

    @property
    def end_dt(self) -> datetime:
        return datetime.combine(self.end + timedelta(days=1), time.min, tzinfo=timezone.utc)

    def apply(self, q):
        q = q.filter(Document.created_at >= self.start_dt, Document.created_at < self.end_dt)
        if self.client_id:
            q = q.filter(Document.client_id == self.client_id)
        if self.channel:
            q = q.filter(Document.channel == self.channel)
        if self.template_id:
            q = q.filter(Document.template_id == self.template_id)
        if self.status:
            q = q.filter(Document.status == self.status)
        return q

    def as_dict(self) -> dict:
        return {"from": self.start.isoformat(), "to": self.end.isoformat(), "channel": self.channel,
                "templateId": self.template_id, "clientId": self.client_id, "status": self.status}


def _pct(part: int, whole: int) -> float:
    return round(part * 100.0 / whole, 2) if whole else 0.0


def summary(f: Filters) -> dict:
    """General statistics (FR-BI-03)."""
    by_status = dict(f.apply(db.session.query(Document.status, func.count(Document.id))).group_by(Document.status).all())
    total = sum(by_status.values())
    signed = sum(by_status.get(s, 0) for s in SIGNED_STATES)

    day = func.date(Document.created_at)
    daily_rows = (
        f.apply(db.session.query(day, func.count(Document.id),
                                 func.sum(case((Document.status.in_(SIGNED_STATES), 1), else_=0))))
        .group_by(day).order_by(day).all()
    )
    daily_map = {str(d): (int(t), int(s or 0)) for d, t, s in daily_rows}
    daily = []
    d = f.start
    while d <= f.end:
        t, s = daily_map.get(str(d), (0, 0))
        daily.append({"date": d.isoformat(), "received": t, "signed": s})
        d += timedelta(days=1)

    by_channel = dict(
        f.apply(db.session.query(Document.channel, func.count(Document.id))
                .filter(Document.status.in_(SIGNED_STATES))).group_by(Document.channel).all()
    )
    top_templates = [
        {"templateId": tid, "name": name, "signed": int(n)}
        for tid, name, n in f.apply(
            db.session.query(Template.id, Template.name, func.count(Document.id))
            .join(Template, Template.id == Document.template_id)
            .filter(Document.status.in_(SIGNED_STATES))
        ).group_by(Template.id, Template.name).order_by(func.count(Document.id).desc()).limit(5).all()
    ]

    durations = [
        (s - c).total_seconds()
        for c, s in f.apply(db.session.query(Document.created_at, Document.signed_at)
                            .filter(Document.signed_at.isnot(None))).limit(5000).all()
    ]
    avg_seconds = round(sum(durations) / len(durations), 2) if durations else None

    return {
        "filters": f.as_dict(),
        "documents": {
            "received": total,
            "signed": signed,
            "deposited": by_status.get(DocumentStatus.DEPOSITED, 0),
            "awaitingSignature": by_status.get(DocumentStatus.AWAITING, 0),
            "pending": by_status.get(DocumentStatus.RECEIVED, 0) + by_status.get(DocumentStatus.PROCESSING, 0),
            "failed": by_status.get(DocumentStatus.FAILED, 0),
            "depositFailed": by_status.get(DocumentStatus.DEPOSIT_FAILED, 0),
            "signedRatePercent": _pct(signed, total),
        },
        "byStatus": by_status,
        "signedByChannel": {c: int(by_channel.get(c, 0)) for c in CHANNELS},
        "daily": daily,
        "topTemplates": top_templates,
        "averageSigningSeconds": avg_seconds,
    }


def segment_contracts(f: Filters, segment: str = "OBA", by_channel: bool = False) -> dict:
    """Number and % of segment customers who signed their contracts (FR-BI-01/02/07).

    customers:  distinct signatories of the segment with >= 1 contract sent in the period
    signed:     of those, distinct signatories with >= 1 contract signed
    contracts:  documents sent / signed for the segment in the period
    """
    def compute(channel: str | None) -> dict:
        q = db.session.query(
            func.count(distinct(Document.signatory_id)),
            func.count(distinct(case((Document.status.in_(SIGNED_STATES), Document.signatory_id)))),
            func.count(Document.id),
            func.sum(case((Document.status.in_(SIGNED_STATES), 1), else_=0)),
        ).join(Signatory, Signatory.id == Document.signatory_id).filter(Signatory.segment == segment)
        q = f.apply(q)
        if channel:
            q = q.filter(Document.channel == channel)
        customers, signed_customers, sent, signed = q.one()
        signed = int(signed or 0)
        return {
            "customers": int(customers),
            "customersSigned": int(signed_customers),
            "customersSignedPercent": _pct(int(signed_customers), int(customers)),
            "contractsSent": int(sent),
            "contractsSigned": signed,
            "contractsSignedPercent": _pct(signed, int(sent)),
        }

    result = {
        "segment": segment,
        "filters": f.as_dict(),
        "formula": {
            "customersSignedPercent": "distinct customers with >= 1 signed contract / distinct customers sent a contract x 100",
            "contractsSignedPercent": "contracts signed / contracts sent for signature x 100",
        },
        "total": compute(f.channel),
    }
    if by_channel:
        channels = [f.channel] if f.channel else CHANNELS
        result["byChannel"] = [{"channel": c, **compute(c)} for c in channels]
    return result


# --------------------------------------------------------------------------- interactive BI
def bi(f: Filters, granularity: str = "day", segment: str = "OBA", include_orgs: bool = False) -> dict:
    """Everything the interactive dashboard needs, in one pass over the period's documents."""
    from collections import Counter, defaultdict

    from ..models import Client

    q = f.apply(db.session.query(
        Document.id, Document.client_id, Document.created_at, Document.signed_at, Document.first_viewed_at,
        Document.status, Document.channel, Document.workflow, Document.template_id, Document.signatory_id,
        Signatory.segment,
    ).join(Signatory, Signatory.id == Document.signatory_id))
    if getattr(f, "segment_only", None):
        q = q.filter(Signatory.segment == f.segment_only)
    rows = q.limit(250_000).all()

    def bucket(dt) -> date:
        d = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()
        if granularity == "week":
            return d - timedelta(days=d.weekday())
        if granularity == "month":
            return d.replace(day=1)
        return d

    periods: list[date] = []
    d = bucket(f.start_dt)
    while d <= f.end:
        periods.append(d)
        if granularity == "week":
            d += timedelta(days=7)
        elif granularity == "month":
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            d += timedelta(days=1)

    trend = defaultdict(lambda: {"received": 0, "signed": 0, "declined": 0, "failed": 0})
    status = Counter()
    channels = defaultdict(lambda: {"received": 0, "signed": 0})
    workflow = Counter()
    templates = Counter()
    seg_sent, seg_signed = defaultdict(set), defaultdict(set)
    hours = []
    viewed = signed = deposited = 0
    orgs = defaultdict(lambda: {"received": 0, "signed": 0, "open": 0, "failed": 0})
    for (_id, cid, created, signed_at, viewed_at, st, ch, wf, tpl, sig_id, seg) in rows:
        b = bucket(created)
        ok = st in SIGNED_STATES
        trend[b]["received"] += 1
        trend[b]["signed"] += ok
        trend[b]["declined"] += st in (DocumentStatus.DECLINED, DocumentStatus.EXPIRED, DocumentStatus.CANCELLED)
        trend[b]["failed"] += st in (DocumentStatus.FAILED, DocumentStatus.DEPOSIT_FAILED)
        status[st] += 1
        channels[ch]["received"] += 1
        channels[ch]["signed"] += ok
        workflow[wf or "api"] += 1
        if tpl and ok:
            templates[tpl] += 1
        viewed += bool(viewed_at or ok)
        signed += ok
        deposited += st == DocumentStatus.DEPOSITED
        if ok and signed_at:
            hours.append(((signed_at - created).total_seconds()) / 3600)
        if seg and seg.upper() == segment:
            seg_sent[ch].add(sig_id)
            if ok:
                seg_signed[ch].add(sig_id)
        o = orgs[cid]
        o["received"] += 1
        o["signed"] += ok
        o["open"] += st in DocumentStatus.OPEN
        o["failed"] += st in (DocumentStatus.FAILED, DocumentStatus.DEPOSIT_FAILED)

    total = len(rows)
    buckets = [("< 1 hour", 0, 1), ("1–24 hours", 1, 24), ("1–3 days", 24, 72), ("3–7 days", 72, 168), ("> 7 days", 168, 1e12)]
    all_sent = set().union(*seg_sent.values()) if seg_sent else set()
    all_signed = set().union(*seg_signed.values()) if seg_signed else set()
    tpl_names = {t.id: f"{t.name} v{t.version}" for t in db.session.query(Template).filter(Template.id.in_(list(templates)))} if templates else {}
    result = {
        "filters": {**f.as_dict(), "granularity": granularity, "segment": segment},
        "kpis": {
            "received": total, "signed": signed, "signedRate": _pct(signed, total),
            "open": sum(status[s] for s in DocumentStatus.OPEN),
            "declined": status[DocumentStatus.DECLINED] + status[DocumentStatus.EXPIRED] + status[DocumentStatus.CANCELLED],
            "failed": status[DocumentStatus.FAILED] + status[DocumentStatus.DEPOSIT_FAILED],
            "medianHoursToSign": round(sorted(hours)[len(hours) // 2], 2) if hours else None,
            "segmentCustomers": len(all_sent), "segmentSigned": len(all_signed),
            "segmentRate": _pct(len(all_signed), len(all_sent)),
        },
        "trend": [{"period": p.isoformat(), **trend.get(p, {"received": 0, "signed": 0, "declined": 0, "failed": 0})}
                  for p in periods],
        "funnel": [{"stage": "Received", "count": total}, {"stage": "Opened", "count": viewed},
                   {"stage": "Signed", "count": signed}, {"stage": "Deposited", "count": deposited}],
        "status": [{"status": s, "count": status[s]} for s in DocumentStatus.ALL if status[s]],
        "channels": [{"channel": c, "received": channels[c]["received"], "signed": channels[c]["signed"],
                      "segmentCustomers": len(seg_sent[c]), "segmentSigned": len(seg_signed[c]),
                      "segmentRate": _pct(len(seg_signed[c]), len(seg_sent[c]))} for c in CHANNELS],
        "workflow": [{"workflow": k, "count": v} for k, v in workflow.items()],
        "templates": [{"templateId": k, "name": tpl_names.get(k, f"#{k}"), "signed": v} for k, v in templates.most_common(6)],
        "timeToSign": [{"bucket": label, "count": sum(1 for h in hours if lo <= h < hi)} for label, lo, hi in buckets],
    }
    if include_orgs:
        names = {c.id: (c.name, c.code, c.signature_quota, c.signatures_used, c.status)
                 for c in db.session.query(Client)}
        result["orgs"] = sorted([
            {"orgId": cid, "name": names.get(cid, ("?",))[0], "code": names.get(cid, ("", ""))[1],
             "quota": names.get(cid, (0, 0, None))[2], "quotaUsed": names.get(cid, (0, 0, 0, 0))[3],
             "rate": _pct(v["signed"], v["received"]), **v}
            for cid, v in orgs.items()], key=lambda r: -r["received"])
    return result

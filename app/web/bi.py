"""Interactive BI dashboard: the page is a shell, charts load from /bi/data."""
from __future__ import annotations

import csv
import io
from datetime import date

from flask import Response, jsonify, render_template, request
from flask_login import current_user

from .. import audit
from ..extensions import db
from ..models import CHANNELS, Alert, Client, Template
from ..services import pki, stats
from . import READERS, bp, is_super, roles_required, selected_org_id


def _filters() -> stats.Filters:
    def d(name):
        try:
            return date.fromisoformat(request.args.get(name, ""))
        except ValueError:
            return None

    tpl = request.args.get("template", "")
    return stats.Filters(start=d("from"), end=d("to"), client_id=selected_org_id(),
                         channel=request.args.get("channel") or None, template_id=int(tpl) if tpl.isdigit() else None)


@bp.get("/")
@roles_required(*READERS)
def dashboard():
    f = _filters()
    org_id = selected_org_id()
    tq = db.session.query(Template)
    if org_id:
        tq = tq.filter((Template.client_id == org_id) | (Template.client_id.is_(None)))
    alerts_q = db.session.query(Alert).filter_by(acknowledged=False)
    if not is_super():
        alerts_q = alerts_q.filter(Alert.client_id == current_user.client_id)
    return render_template(
        "web/dashboard.html", f=f, channels=CHANNELS, templates=tq.order_by(Template.name).all(),
        orgs=db.session.query(Client).order_by(Client.is_main.desc(), Client.name).all() if is_super() else [],
        org=db.session.get(Client, org_id) if org_id else None, cert=pki.current_certificate(),
        alerts=alerts_q.order_by(Alert.created_at.desc()).limit(5).all(),
        segment=request.args.get("segment", "OBA").upper())


@bp.get("/bi/data")
@roles_required(*READERS)
def bi_data():
    gran = request.args.get("granularity", "day")
    if gran not in ("day", "week", "month"):
        gran = "day"
    data = stats.bi(_filters(), gran, request.args.get("segment", "OBA").upper() or "OBA",
                    include_orgs=is_super() and not selected_org_id())
    return jsonify(data)


@bp.get("/dashboard/export.csv")
@roles_required(*READERS)
def dashboard_export():
    f = _filters()
    segment = request.args.get("segment", "OBA").upper()
    data = stats.bi(f, request.args.get("granularity", "day"), segment, include_orgs=is_super() and not selected_org_id())
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["CATICS-SIGN statistics", f"{f.start} to {f.end}"])
    w.writerow([])
    w.writerow(["Metric", "Value"])
    for k, v in data["kpis"].items():
        w.writerow([k, v])
    w.writerow([])
    w.writerow(["Channel", "Received", "Signed", f"{segment} customers", f"{segment} signed", f"{segment} %"])
    for c in data["channels"]:
        w.writerow([c["channel"], c["received"], c["signed"], c["segmentCustomers"], c["segmentSigned"], c["segmentRate"]])
    w.writerow([])
    w.writerow(["Period", "Received", "Signed", "Declined/expired/cancelled", "Failed"])
    for t in data["trend"]:
        w.writerow([t["period"], t["received"], t["signed"], t["declined"], t["failed"]])
    if data.get("orgs"):
        w.writerow([])
        w.writerow(["Organisation", "Received", "Signed", "Rate %", "Open", "Failed", "Quota", "Quota used"])
        for o in data["orgs"]:
            w.writerow([o["name"], o["received"], o["signed"], o["rate"], o["open"], o["failed"], o["quota"] or "", o["quotaUsed"]])
    audit.record("stats.exported", details=f.as_dict(), commit=True)
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=catics-sign-stats-{f.start}-{f.end}.csv"})

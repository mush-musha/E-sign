"""Request signatures (multi-recipient), bulk send, agreement actions and the e-mail outbox."""
from __future__ import annotations

import csv
import io
import uuid

from flask import Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from .. import storage
from ..errors import ApiError
from ..extensions import db
from ..models import CHANNELS, Client, Document, EmailMessage, Template
from ..services import agreements, pdf_tools, signing
from . import ADMINS, SENDERS, bp, check_owner, is_super, roles_required, scope
from .views import _doc_or_404, _templates_for


def _org_for_post() -> Client:
    if is_super():
        org = db.session.get(Client, int(request.form.get("org") or 0) or 0)
        if org is None:
            raise ApiError("VALIDATION_ERROR", "Choose the organisation sending this document.", 422, "org")
        return org
    return current_user.client


def _source_pdf(org: Client, fields_prefix: str = "field_") -> tuple[bytes, object]:
    f = request.form
    if f.get("source") == "drive":
        from ..services import gdrive

        conn = gdrive.connection(org.id)
        if conn is None:
            raise ApiError("VALIDATION_ERROR", "Google Drive is not connected for this organisation.", 422, "drive")
        if not f.get("drive_file_id"):
            raise ApiError("VALIDATION_ERROR", "Choose a PDF from Google Drive.", 422, "drive")
        try:
            data, _name = gdrive.download_pdf(conn, f["drive_file_id"])
        except gdrive.DriveError as err:
            raise ApiError("VALIDATION_ERROR", str(err), 422, "drive") from err
        return data, None
    if f.get("source") == "template":
        tpl = signing.find_template(org, f.get("template"))
        values = {k[len(fields_prefix):]: v for k, v in f.items() if k.startswith(fields_prefix)}
        return pdf_tools.fill_template(storage.load(tpl.storage_key), values), tpl
    up = request.files.get("pdf")
    if not up or not up.filename:
        raise ApiError("VALIDATION_ERROR", "Choose a PDF file.", 422, "pdf")
    return up.read(), None


def _send_at():
    """'Send later' date-time from the form, converted with the browser's UTC offset."""
    f = request.form
    if f.get("when") != "later" or not f.get("send_at"):
        return None
    from datetime import datetime, timedelta, timezone

    try:
        local = datetime.fromisoformat(f["send_at"])
    except ValueError:
        raise ApiError("VALIDATION_ERROR", "Choose a valid date and time to send.", 422, "send_at") from None
    offset = f.get("tz_offset", "0").lstrip("-")
    minutes = int(offset) * (-1 if f.get("tz_offset", "0").startswith("-") else 1) if offset.isdigit() else 0
    # getTimezoneOffset() = UTC − local, in minutes
    when = (local + timedelta(minutes=minutes)).replace(tzinfo=timezone.utc)
    from ..models import utcnow

    if when < utcnow():
        raise ApiError("VALIDATION_ERROR", "The send date is in the past.", 422, "send_at")
    return when


def _int(name, default=None):
    v = (request.form.get(name) or "").strip()
    return int(v) if v.isdigit() else default


@bp.route("/send/quick", methods=["GET", "POST"])
@roles_required(*SENDERS)
def send_quick():
    """One-page request (recipients only, signatures on a signature page)."""
    orgs = db.session.query(Client).filter_by(status="active").order_by(Client.is_main.desc(), Client.name).all() if is_super() else []
    templates = _templates_for(None if is_super() else current_user.client_id)
    if request.method == "POST":
        f = request.form
        try:
            org = _org_for_post()
            pdf, tpl = _source_pdf(org)
            names, emails = f.getlist("r_name"), f.getlist("r_email")
            roles, auths, codes = f.getlist("r_role"), f.getlist("r_auth"), f.getlist("r_code")
            recipients = []
            for i, (n, e) in enumerate(zip(names, emails)):
                if not n.strip() and not e.strip():
                    continue
                recipients.append({"name": n, "email": e, "role": roles[i] if i < len(roles) else "signer",
                                   "authMethod": auths[i] if i < len(auths) else "none",
                                   "accessCode": codes[i] if i < len(codes) else "", "order": i + 1})
            doc = agreements.create(
                org, pdf=pdf, title=f.get("title") or (tpl.name if tpl else "Document"), recipients=recipients,
                sender=current_user, routing=f.get("routing", "sequential"), message=f.get("message"),
                expires_days=_int("expires_days"), reminder_days=_int("reminder_days"),
                initials=f.get("initials") == "on", channel=f.get("channel") or "web",
                external_reference=f.get("external_reference") or None, template=tpl, segment=f.get("segment") or None,
                deposit_target_id="default" if f.get("deposit") == "on" else None, send_at=_send_at(),
                save_to_drive=(f.get("save_to_drive") == "on") if f.get("drive_option") else None,
                save_contacts=f.get("save_contacts") == "on")
            n = len([r for r in recipients if r['role'] != 'cc'])
            if doc.scheduled_at:
                flash(f"Scheduled: {n} recipient(s) will receive it on {doc.scheduled_at:%d %b %Y at %H:%M} UTC.", "success")
            else:
                flash(f"Sent for signature to {n} recipient(s).", "success")
            return redirect(url_for("web.document_detail", public_id=doc.public_id))
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
    from ..services import gdrive
    from .contacts import contacts_for

    oid = None if is_super() else current_user.client_id
    drive = gdrive.connection(oid)
    return render_template("web/send.html", orgs=orgs, templates=templates, channels=CHANNELS, form=request.form,
                           contacts=contacts_for(oid), drive=drive, drive_configured=gdrive.configured())


@bp.route("/send/bulk", methods=["GET", "POST"])
@roles_required(*SENDERS)
def bulk_send():
    from ..models import BulkSend
    from ..services import bulk as bulksvc

    orgs = db.session.query(Client).filter_by(status="active").order_by(Client.is_main.desc(), Client.name).all() if is_super() else []
    templates = _templates_for(None if is_super() else current_user.client_id)
    if request.method == "POST":
        f = request.form
        try:
            org = _org_for_post()
            sheet = request.files.get("sheet") or request.files.get("csv")
            if not sheet or not sheet.filename:
                raise ApiError("VALIDATION_ERROR", "Choose the spreadsheet (CSV or Excel) listing the recipients.", 422,
                               "sheet")
            source = "template" if f.get("source") == "template" else "upload"
            tpl, pdf = None, None
            if source == "template":
                tpl = signing.find_template(org, f.get("template"))
            else:
                up = request.files.get("pdf")
                pdf = up.read() if up and up.filename else None
            b = bulksvc.create(org, current_user, filename=sheet.filename, data=sheet.read(5_000_000), source=source,
                               pdf=pdf, template=tpl, name=f.get("name", ""), title_pattern=f.get("title", ""),
                               options=_bulk_options())
            return redirect(url_for("web.bulk_detail", pid=b.public_id))
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
    q = db.session.query(BulkSend)
    if not is_super():
        q = q.filter(BulkSend.client_id == current_user.client_id)
    history = q.order_by(BulkSend.created_at.desc()).limit(30).all()
    return render_template("web/bulk_send.html", orgs=orgs, templates=templates, history=history,
                           sms_on=_sms_on())


def _sms_on() -> bool:
    from ..services import sms

    return sms.available()


def _bulk_options(existing: dict | None = None) -> dict:
    f = request.form
    o = dict(existing or {})
    o.update({"message": (f.get("message") or "").strip()[:2000] or None,
              "expires_days": _int("expires_days"), "reminder_days": _int("reminder_days"),
              "initials": f.get("initials") == "on", "deposit": f.get("deposit") == "on",
              "pdf_language": f.get("pdf_language") if f.get("pdf_language") in ("en", "fr") else None,
              "auth": f.get("auth") if f.get("auth") in ("none", "email_otp", "sms_otp") else "none",
              "notify": f.get("notify") if f.get("notify") in ("email", "sms", "whatsapp") else "email"})
    return o


def _bulk_or_404(pid):
    from ..models import BulkSend

    b = db.session.query(BulkSend).filter_by(public_id=pid).one_or_none() or abort(404)
    if not is_super() and b.client_id != current_user.client_id:
        abort(404)
    return b


@bp.get("/send/bulk/<pid>")
@roles_required(*SENDERS)
def bulk_detail(pid):
    from ..models import BulkRow
    from ..services import bulk as bulksvc

    b = _bulk_or_404(pid)
    show = request.args.get("show", "invalid" if b.status == "preview" else "all")
    q = db.session.query(BulkRow).filter_by(bulk_id=b.id)
    if show in ("invalid", "pending", "sent", "failed", "skipped"):
        q = q.filter(BulkRow.status == show)
    rows = q.order_by(BulkRow.row_number).limit(500).all()
    preview_rows = db.session.query(BulkRow).filter_by(bulk_id=b.id).order_by(BulkRow.row_number).limit(3).all()
    return render_template("web/bulk_detail.html", b=b, rows=rows, show=show, counts=bulksvc.counts(b),
                           slots=bulksvc.slots(b), roles=bulksvc.roles_for(b), preview_rows=preview_rows,
                           sms_on=_sms_on())


@bp.post("/send/bulk/<pid>/<action>")
@roles_required(*SENDERS)
def bulk_action(pid, action):
    from ..services import bulk as bulksvc

    b = _bulk_or_404(pid)
    f = request.form
    try:
        if action == "mapping" and b.status == "preview":
            cols = set(b.columns or [])
            b.mapping = {s["key"]: f.get(f"map_{s['key']}") for s in bulksvc.slots(b)
                         if f.get(f"map_{s['key']}") in cols}
            fixed = {}
            for r in bulksvc.roles_for(b):
                if f.get(f"fixed_{r['key']}") == "on":
                    fixed[r["key"]] = {"name": (f.get(f"fixed_{r['key']}_name") or "").strip()[:200],
                                       "email": (f.get(f"fixed_{r['key']}_email") or "").strip().lower()[:255]}
            b.fixed = fixed
            b.mapping = {k: v for k, v in b.mapping.items() if k.split(".")[0] not in fixed}
            b.name = (f.get("name") or b.name).strip()[:255]
            b.title_pattern = (f.get("title") or b.title_pattern).strip()[:255]
            b.options = _bulk_options(b.options)
            result = bulksvc.check(b)
            db.session.commit()
            if f.get("go") == "send":
                n = bulksvc.start(b)
                flash(f"Sending {n} document(s)…", "success")
            else:
                flash(f"{result['valid']} row(s) ready, {result['invalid']} to fix.", "success" if not result["invalid"] else "info")
        elif action == "cancel":
            n = bulksvc.cancel(b, recall=f.get("recall") == "on", by=current_user.email)
            flash("Sending stopped." + (f" {n} unsigned document(s) recalled." if n else ""), "success")
        elif action == "retry":
            n = bulksvc.retry_failed(b)
            flash(f"Retrying {n} row(s)…", "success")
        elif action == "remind":
            n = bulksvc.remind_unsigned(b, actor=current_user.email)
            flash(f"Reminder sent for {n} document(s)." if n else "Nobody is waiting to sign.", "success" if n else "info")
        elif action == "discard" and b.status == "preview":
            from ..models import BulkRow

            db.session.query(BulkRow).filter_by(bulk_id=b.id).delete()
            if b.pdf_key:
                storage.delete(b.pdf_key)
            db.session.delete(b)
            db.session.commit()
            flash("Bulk send discarded.", "success")
            return redirect(url_for("web.bulk_send"))
        else:
            abort(400)
    except ApiError as err:
        db.session.rollback()
        flash(err.message, "error")
    return redirect(url_for("web.bulk_detail", pid=pid))


@bp.get("/send/bulk/<pid>/status.json")
@roles_required(*SENDERS)
def bulk_status(pid):
    from ..services import bulk as bulksvc

    return bulksvc.counts(_bulk_or_404(pid))


@bp.get("/send/bulk/<pid>/results.csv")
@roles_required(*SENDERS)
def bulk_results(pid):
    from ..services import bulk as bulksvc

    b = _bulk_or_404(pid)
    return Response(bulksvc.results_csv(b), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=bulk-{b.public_id[:8]}-results.csv"})


@bp.get("/send/bulk/sample.csv")
@roles_required(*SENDERS)
def bulk_sample():
    from ..services import bulk as bulksvc

    tpl = None
    if request.args.get("template", "").isdigit():
        tpl = db.session.get(Template, int(request.args["template"]))
        if tpl is not None and tpl.client_id not in (None, current_user.client_id) and not is_super():
            tpl = None
    return Response(bulksvc.sample_csv(tpl), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=bulk-send-sample.csv"})


@bp.post("/documents/<public_id>/remind")
@roles_required(*SENDERS)
def document_remind(public_id):
    doc = _doc_or_404(public_id)
    n = agreements.remind(doc, actor=current_user.email)
    flash(f"Reminder sent to {n} recipient(s)." if n else "Nobody is waiting on this document.", "success" if n else "info")
    return redirect(url_for("web.document_detail", public_id=public_id))


@bp.post("/documents/<public_id>/retry-seal")
@roles_required(*SENDERS)
def document_retry_seal(public_id):
    """Everyone signed but sealing failed (e.g. certificate or timestamp problem): try again."""
    from ..models import DocumentStatus

    doc = _doc_or_404(public_id)
    pending = [r for r in doc.recipients if r.role in agreements.ACTIVE_ROLES and r.status in ("waiting", "sent", "viewed")]
    if doc.workflow != "agreement" or doc.status != DocumentStatus.FAILED or pending:
        flash("This document cannot be sealed again.", "error")
        return redirect(url_for("web.document_detail", public_id=public_id))
    doc.status, doc.error_code, doc.error_message = DocumentStatus.OUT_FOR_SIGNATURE, None, None
    from .. import audit

    audit.record("agreement.seal_retried", object_type="document", object_id=doc.public_id, client_id=doc.client_id)
    db.session.commit()
    agreements.advance(doc)
    db.session.refresh(doc)
    if doc.status == DocumentStatus.FAILED:
        flash("Sealing failed again: " + (doc.error_message or ""), "error")
    else:
        flash("The document is sealed and was sent to everyone.", "success")
    return redirect(url_for("web.document_detail", public_id=public_id))


@bp.post("/documents/<public_id>/send-now")
@roles_required(*SENDERS)
def document_send_now(public_id):
    doc = _doc_or_404(public_id)
    try:
        agreements.send_now(doc, actor=current_user.email)
        flash("Sent now.", "success")
    except ApiError as err:
        flash(err.message, "error")
    return redirect(url_for("web.document_detail", public_id=public_id))


@bp.post("/documents/<public_id>/drive")
@roles_required(*SENDERS)
def document_save_drive(public_id):
    from ..services import gdrive

    doc = _doc_or_404(public_id)
    if not doc.signed_key or gdrive.connection(doc.client_id) is None:
        flash("Google Drive is not connected, or the document is not signed yet.", "error")
    elif gdrive.save_signed(doc.id):
        flash("Saved to Google Drive.", "success")
    else:
        flash("Could not save to Google Drive – see Alerts.", "error")
    return redirect(url_for("web.document_detail", public_id=public_id))


@bp.post("/documents/<public_id>/cancel")
@roles_required(*SENDERS)
def document_cancel(public_id):
    doc = _doc_or_404(public_id)
    try:
        agreements.cancel(doc, request.form.get("reason", ""), current_user.email)
        flash("Signature request cancelled. Recipients were notified.", "success")
    except ApiError as err:
        flash(err.message, "error")
    return redirect(url_for("web.document_detail", public_id=public_id))


# --------------------------------------------------------------------------- outbox
@bp.get("/outbox")
@roles_required(*ADMINS)
def outbox():
    q = scope(db.session.query(EmailMessage), EmailMessage.client_id)
    if request.args.get("q"):
        like = f"%{request.args['q']}%"
        q = q.filter(EmailMessage.to_email.ilike(like) | EmailMessage.subject.ilike(like))
    p = q.order_by(EmailMessage.id.desc()).paginate(page=max(int(request.args.get("page", 1) or 1), 1), per_page=40,
                                                   error_out=False)
    from ..models import SmsMessage

    sq = scope(db.session.query(SmsMessage), SmsMessage.client_id)
    if request.args.get("q"):
        sq = sq.filter(SmsMessage.to_phone.ilike(f"%{request.args['q']}%"))
    texts = sq.order_by(SmsMessage.id.desc()).limit(30).all()
    return render_template("web/outbox.html", p=p, texts=texts)


@bp.get("/outbox/<int:mid>")
@roles_required(*ADMINS)
def outbox_preview(mid):
    m = db.session.get(EmailMessage, mid) or abort(404)
    check_owner(m.client_id) if m.client_id else (None if is_super() else abort(404))
    resp = Response(m.body_html, mimetype="text/html")
    # E-mail HTML uses inline styles: allow them here only, with no scripts and no network access.
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data: 'self'; sandbox"
    return resp

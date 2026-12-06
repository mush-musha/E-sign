"""Zoho Sign-style flows: the 4-step send wizard (Add documents › Recipients › Place fields ›
Review & send), Sign Myself, drafts, and templates with roles and fields."""
from __future__ import annotations

import io
import re
import secrets

from flask import Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from pypdf import PdfReader, PdfWriter

from .. import audit, storage
from ..errors import ApiError
from ..extensions import db
from ..models import Client, Document, DocumentStatus, Field, Folder
from ..services import agreement_pdf, agreements, gdrive, signing
from ..services import fields as fieldsvc
from . import ADMINS, READERS, SENDERS, bp, is_super, roles_required
from .views import _doc_or_404, _template_or_404, _templates_for

STEPS = [("documents", "Add documents"), ("recipients", "Recipients"), ("fields", "Place fields"),
         ("review", "Review & send")]
SELF_STEPS = [("documents", "Add document"), ("fields", "Place fields"), ("review", "Sign")]


def _types() -> dict:
    from flask import g

    from .. import i18n

    return {k: i18n.translate(v, getattr(g, "lang", "en") or "en") for k, v in Field.TYPES.items()}


def _orgs():
    return db.session.query(Client).filter_by(status="active").order_by(Client.is_main.desc(), Client.name).all() if is_super() else []


def _org_for_post() -> Client:
    if is_super():
        org = db.session.get(Client, int(request.form.get("org") or 0) or 0)
        if org is None:
            raise ApiError("VALIDATION_ERROR", "Choose the organisation.", 422, "org")
        return org
    return current_user.client


def merge_pdfs(parts: list[bytes]) -> bytes:
    if len(parts) == 1:
        return parts[0]
    writer = PdfWriter()
    for data in parts:
        for page in PdfReader(io.BytesIO(data)).pages:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _draft_or_404(public_id) -> Document:
    doc = _doc_or_404(public_id)
    if doc.status != DocumentStatus.DRAFT:
        flash("This document was already sent.", "info")
        abort(Response(status=302, headers={"Location": url_for("web.document_detail", public_id=public_id)}))
    return doc


def _steps(doc: Document | None):
    return SELF_STEPS if doc is not None and (doc.options or {}).get("self") else STEPS


def _folders(client_id):
    return db.session.query(Folder).filter_by(client_id=client_id).order_by(Folder.name).all() if client_id else []


# --------------------------------------------------------------------------- step 1: add documents
@bp.route("/send", methods=["GET", "POST"])
@bp.route("/sign-myself", methods=["GET", "POST"], endpoint="sign_myself")
@roles_required(*SENDERS)
def send():
    self_sign = request.path.startswith("/sign-myself")
    oid = None if is_super() else current_user.client_id
    if request.method == "POST":
        f = request.form
        try:
            org = _org_for_post()
            tpl = None
            if f.get("source") == "template":
                tpl = signing.find_template(org, f.get("template"))
                pdf, title = storage.load(tpl.storage_key), f.get("title") or tpl.name
            elif f.get("source") == "drive":
                conn = gdrive.connection(org.id)
                if conn is None or not f.get("drive_file_id"):
                    raise ApiError("VALIDATION_ERROR", "Choose a PDF from Google Drive.", 422, "drive")
                try:
                    pdf, name = gdrive.download_pdf(conn, f["drive_file_id"])
                except gdrive.DriveError as err:
                    raise ApiError("VALIDATION_ERROR", str(err), 422, "drive") from err
                title = f.get("title") or re.sub(r"\.pdf$", "", name, flags=re.I)
            else:
                files = [u for u in request.files.getlist("pdf") if u and u.filename]
                if not files:
                    raise ApiError("VALIDATION_ERROR", "Add at least one PDF.", 422, "pdf")
                parts = [u.read() for u in files]
                for u, data in zip(files, parts):
                    if not data.startswith(b"%PDF"):
                        raise ApiError("VALIDATION_ERROR", f"{u.filename} is not a PDF.", 422, "pdf")
                try:
                    pdf = merge_pdfs(parts)
                except Exception as exc:  # noqa: BLE001
                    raise ApiError("INVALID_PDF", "One of the PDFs could not be read.", 422, "pdf") from exc
                title = f.get("title") or re.sub(r"\.pdf$", "", files[0].filename, flags=re.I)
            folder_id = int(f["folder"]) if f.get("folder", "").isdigit() else None
            if folder_id and not db.session.query(Folder.id).filter_by(id=folder_id, client_id=org.id).first():
                folder_id = None
            doc = agreements.create_draft(org, pdf=pdf, title=title, sender=current_user, template=tpl,
                                          self_sign=self_sign, folder_id=folder_id)
            from ..services import pdf_tools

            existing = pdf_tools.count_signatures(pdf)
            if existing:
                flash(f"This PDF already carries {existing} digital signature(s). They will be kept as images on "
                      "the pages and the platform's seal will replace them; the original file stays downloadable "
                      "unchanged.", "info")
            nxt = "fields" if self_sign else "recipients"
            return redirect(url_for("web.draft_step", public_id=doc.public_id, step=nxt))
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
    templates = [t for t in _templates_for(oid)]
    use = request.args.get("template", "")
    return render_template("web/wizard_documents.html", orgs=_orgs(), templates=templates, steps=SELF_STEPS if self_sign else STEPS,
                           step="documents", self_sign=self_sign, drive=gdrive.connection(oid), folders=_folders(oid),
                           use_template=use, form=request.form)


# --------------------------------------------------------------------------- steps 2-4
@bp.route("/documents/<public_id>/edit/<step>", methods=["GET", "POST"])
@roles_required(*SENDERS)
def draft_step(public_id, step):
    doc = _draft_or_404(public_id)
    self_sign = bool((doc.options or {}).get("self"))
    if step not in {s for s, _ in _steps(doc)} or step == "documents":
        abort(404)
    if step == "recipients":
        return _recipients_step(doc)
    if step == "fields":
        owners = [r for r in doc.recipients if r.role != "cc"]
        cfg = {"mode": "document", "pages": doc.page_count or 1,
               "pageUrl": url_for("web.draft_page", public_id=doc.public_id, n=0)[:-5],
               "saveUrl": url_for("web.draft_fields", public_id=doc.public_id),
               "owners": [{"id": str(r.id), "name": r.name or r.role_name or r.email, "email": r.email,
                           "role": r.role} for r in owners],
               "fields": [{**f.as_dict(), "owner": str(f.recipient_id)} for f in doc.fields],
               "types": _types(), "sizes": Field.DEFAULT_SIZE}
        nxt = url_for("web.draft_step", public_id=doc.public_id, step="review")
        back = url_for("web.send") if self_sign else url_for("web.draft_step", public_id=doc.public_id, step="recipients")
        return render_template("web/wizard_fields.html", d=doc, cfg=cfg, steps=_steps(doc), step="fields",
                               next_url=nxt, back_url=back, self_sign=self_sign)
    return _review_step(doc)


def _recipients_step(doc: Document):
    if request.method == "POST":
        f = request.form
        ids, names, emails = f.getlist("r_id"), f.getlist("r_name"), f.getlist("r_email")
        roles, auths, codes = f.getlist("r_role"), f.getlist("r_auth"), f.getlist("r_code")
        langs = f.getlist("r_lang")
        phones, notifies = f.getlist("r_phone"), f.getlist("r_notify")
        items = []
        for i, (n, e) in enumerate(zip(names, emails)):
            if not n.strip() and not e.strip() and not (ids[i] if i < len(ids) else ""):
                continue
            items.append({"id": ids[i] if i < len(ids) else "", "name": n, "email": e,
                          "role": roles[i] if i < len(roles) else "signer",
                          "authMethod": auths[i] if i < len(auths) else "none",
                          "accessCode": codes[i] if i < len(codes) else "", "order": i + 1,
                          "language": langs[i] if i < len(langs) else None,
                          "phone": phones[i] if i < len(phones) else None,
                          "notifyBy": notifies[i] if i < len(notifies) else "email"})
        try:
            agreements.set_recipients(doc, items, f.get("routing", "sequential"))
            if f.get("message") is not None:
                doc.message = f.get("message") or None
                db.session.commit()
            if f.get("go") == "close":
                flash("Draft saved.", "success")
                return redirect(url_for("web.documents", tab="drafts"))
            return redirect(url_for("web.draft_step", public_id=doc.public_id, step="fields"))
        except ApiError as err:
            db.session.rollback()
            if f.get("go") == "close":
                flash("Draft kept. Some recipient details were not saved: " + err.message, "info")
                return redirect(url_for("web.documents", tab="drafts"))
            flash(err.message, "error")
    from .contacts import contacts_for

    from ..services import sms

    return render_template("web/wizard_recipients.html", d=doc, steps=_steps(doc), step="recipients",
                           contacts=contacts_for(doc.client_id), sms_on=sms.available(),
                           whatsapp_on=sms.whatsapp_available())


def _review_step(doc: Document):
    self_sign = bool((doc.options or {}).get("self"))
    conn = gdrive.connection(doc.client_id)
    if request.method == "POST":
        f = request.form
        from .sending import _int, _send_at

        if f.get("pdf_language") in ("en", "fr"):
            doc.options = {**(doc.options or {}), "pdf_language": f["pdf_language"]}
        try:
            doc = agreements.send_draft(
                doc, actor=current_user, send_at=None if self_sign else _send_at(),
                expires_days=_int("expires_days"), reminder_days=None if self_sign else _int("reminder_days"),
                message=f.get("message") if not self_sign else None,
                save_to_drive=(f.get("save_to_drive") == "on") if conn else None,
                deposit=f.get("deposit") == "on", initials=f.get("initials") == "on")
        except ApiError as err:
            db.session.rollback()
            flash(err.message, "error")
            return redirect(url_for("web.draft_step", public_id=doc.public_id, step="review"))
        if self_sign:
            me = doc.recipients[0]
            return redirect(url_for("web.ceremony", token=me.token))
        if doc.scheduled_at:
            flash(f"Scheduled for {doc.scheduled_at:%d %b %Y at %H:%M} UTC.", "success")
        else:
            flash("Sent for signature.", "success")
        return redirect(url_for("web.document_detail", public_id=doc.public_id))
    counts = {}
    for fl in doc.fields:
        counts.setdefault(fl.recipient_id, []).append(fl.type)
    problems = fieldsvc.check_ready(doc)
    return render_template("web/wizard_review.html", d=doc, steps=_steps(doc), step="review", counts=counts,
                           problems=problems, drive=conn, self_sign=self_sign, types=Field.TYPES)


@bp.post("/documents/<public_id>/fields")
@roles_required(*SENDERS)
def draft_fields(public_id):
    doc = _draft_or_404(public_id)
    data = request.get_json(silent=True) or {}
    try:
        n = fieldsvc.replace_document_fields(doc, data.get("fields"))
        db.session.commit()
    except ApiError as err:
        db.session.rollback()
        return jsonify({"ok": False, "error": err.message}), 422
    return jsonify({"ok": True, "saved": n})


@bp.get("/documents/<public_id>/page/<int:n>.png")
@roles_required(*READERS)
def draft_page(public_id, n):
    doc = _doc_or_404(public_id)
    pdf = storage.load(doc.original_key)
    if not 1 <= n <= (doc.page_count or 1):
        abort(404)
    return Response(agreement_pdf.render_page_png(pdf, n - 1, 1000), mimetype="image/png",
                    headers={"Cache-Control": "private, max-age=600"})


@bp.post("/documents/<public_id>/discard")
@roles_required(*SENDERS)
def draft_discard(public_id):
    doc = _draft_or_404(public_id)
    agreements.discard_draft(doc)
    flash("Draft deleted.", "success")
    return redirect(url_for("web.documents", tab="drafts"))


# --------------------------------------------------------------------------- folders
@bp.post("/folders")
@roles_required(*SENDERS)
def folder_create():
    oid = int(request.form["org"]) if is_super() and request.form.get("org", "").isdigit() else current_user.client_id
    name = (request.form.get("name") or "").strip()[:120]
    if not oid or len(name) < 1:
        flash("Enter a folder name" + ("" if oid else " and choose an organisation") + ".", "error")
    elif db.session.query(Folder.id).filter_by(client_id=oid, name=name).first():
        flash("A folder with that name exists.", "error")
    else:
        f = Folder(client_id=oid, name=name, created_by_id=current_user.id)
        db.session.add(f)
        db.session.commit()
        flash(f"Folder “{name}” created.", "success")
        return redirect(url_for("web.documents", folder=f.id))
    return redirect(request.referrer or url_for("web.documents"))


@bp.post("/folders/<int:fid>/delete")
@roles_required(*SENDERS)
def folder_delete(fid):
    f = db.session.get(Folder, fid) or abort(404)
    if not is_super() and f.client_id != current_user.client_id:
        abort(404)
    db.session.query(Document).filter_by(folder_id=f.id).update({"folder_id": None})
    db.session.delete(f)
    db.session.commit()
    flash("Folder deleted. Its documents are still in All documents.", "success")
    return redirect(url_for("web.documents"))


@bp.post("/documents/move")
@roles_required(*SENDERS)
def documents_move():
    ids = request.form.getlist("doc")
    target = request.form.get("folder", "")
    if not target or not ids:
        flash("Select documents and a folder.", "info")
        return redirect(request.referrer or url_for("web.documents"))
    fid = int(target) if target.isdigit() else None
    moved = 0
    for pid in ids[:200]:
        doc = db.session.query(Document).filter_by(public_id=pid).one_or_none()
        if doc is None or (not is_super() and doc.client_id != current_user.client_id):
            continue
        if fid and not db.session.query(Folder.id).filter_by(id=fid, client_id=doc.client_id).first():
            continue
        doc.folder_id = fid
        moved += 1
    db.session.commit()
    flash(f"Moved {moved} document(s).", "success" if moved else "info")
    return redirect(request.referrer or url_for("web.documents"))


# --------------------------------------------------------------------------- templates with roles
@bp.route("/templates/<int:tid>/edit", methods=["GET", "POST"])
@roles_required(*ADMINS)
def template_edit(tid):
    tpl = _template_or_404(tid, write=True)
    if request.method == "POST":
        f = request.form
        names, kinds = f.getlist("role_name"), f.getlist("role_kind")
        keys = f.getlist("role_key")
        roles = []
        for i, name in enumerate(names):
            name = name.strip()[:120]
            if not name:
                continue
            key = keys[i] if i < len(keys) and keys[i] else f"r{secrets.token_hex(3)}"
            kind = kinds[i] if i < len(kinds) and kinds[i] in ("signer", "approver", "cc") else "signer"
            roles.append({"key": key, "name": name, "role": kind, "order": len(roles) + 1})
        if not roles:
            flash("Add at least one role, for example Employee or Customer.", "error")
            return redirect(request.url)
        kept = {r["key"] for r in roles}
        db.session.query(Field).filter(Field.template_id == tpl.id, Field.role_key.notin_(kept)).delete(
            synchronize_session=False)
        tpl.roles = roles
        tpl.routing = f.get("routing") if f.get("routing") in ("sequential", "parallel") else "sequential"
        tpl.message = (f.get("message") or "").strip() or None
        tpl.name = (f.get("name") or tpl.name).strip()[:200] or tpl.name
        audit.record("template.roles_saved", object_type="template", object_id=tpl.id, client_id=tpl.client_id,
                     details={"roles": [r["name"] for r in roles]})
        db.session.commit()
        if f.get("go") == "fields":
            return redirect(url_for("web.template_fields_editor", tid=tpl.id))
        flash("Template saved.", "success")
        return redirect(url_for("web.templates"))
    roles = tpl.roles or [{"key": "r1", "name": "Signer", "role": "signer", "order": 1}]
    nfields = db.session.query(Field).filter_by(template_id=tpl.id).count()
    return render_template("web/template_edit.html", t=tpl, roles=roles, nfields=nfields)


@bp.get("/templates/<int:tid>/fields")
@roles_required(*ADMINS)
def template_fields_editor(tid):
    tpl = _template_or_404(tid, write=True)
    if not tpl.roles:
        flash("Add roles first.", "info")
        return redirect(url_for("web.template_edit", tid=tid))
    cfg = {"mode": "template", "pages": tpl.page_count or 1,
           "pageUrl": url_for("web.template_page", tid=tid, n=0)[:-5],
           "saveUrl": url_for("web.template_fields_save", tid=tid),
           "owners": [{"id": r["key"], "name": r["name"], "email": "", "role": r.get("role", "signer")}
                      for r in tpl.roles if r.get("role") != "cc"],
           "fields": [{**f.as_dict(), "owner": f.role_key} for f in fieldsvc.template_fields(tpl)],
           "types": _types(), "sizes": Field.DEFAULT_SIZE}
    return render_template("web/wizard_fields.html", d=None, t=tpl, cfg=cfg, steps=None, step="fields",
                           next_url=url_for("web.templates"), back_url=url_for("web.template_edit", tid=tid),
                           self_sign=False)


@bp.post("/templates/<int:tid>/fields")
@roles_required(*ADMINS)
def template_fields_save(tid):
    tpl = _template_or_404(tid, write=True)
    data = request.get_json(silent=True) or {}
    try:
        n = fieldsvc.replace_template_fields(tpl, data.get("fields"))
        db.session.commit()
    except ApiError as err:
        db.session.rollback()
        return jsonify({"ok": False, "error": err.message}), 422
    return jsonify({"ok": True, "saved": n})


@bp.get("/templates/<int:tid>/page/<int:n>.png")
@roles_required(*READERS)
def template_page(tid, n):
    tpl = _template_or_404(tid)
    if not 1 <= n <= (tpl.page_count or 1):
        abort(404)
    return Response(agreement_pdf.render_page_png(storage.load(tpl.storage_key), n - 1, 1000), mimetype="image/png",
                    headers={"Cache-Control": "private, max-age=600"})


# --------------------------------------------------------------------------- deleting documents (super admin)
@bp.post("/documents/delete")
@roles_required("superadmin")
def documents_delete():
    """Delete the selected documents for good."""
    from ..services import purge

    pids = request.form.getlist("doc")[:1000]
    if not pids:
        flash("Select the documents to delete.", "info")
        return redirect(request.referrer or url_for("web.documents"))
    ids = [i for (i,) in db.session.query(Document.id).filter(Document.public_id.in_(pids))]
    n = purge.delete_documents(ids, actor=current_user.email)
    flash(f"Deleted {n} document(s).", "success")
    return redirect(url_for("web.documents"))


@bp.post("/documents/<public_id>/delete")
@roles_required("superadmin")
def document_delete(public_id):
    from ..services import purge

    doc = db.session.query(Document).filter_by(public_id=public_id).one_or_none() or abort(404)
    title = doc.title or doc.external_reference
    purge.delete_documents([doc.id], actor=current_user.email)
    flash(f"“{title}” was deleted.", "success")
    return redirect(url_for("web.documents"))


@bp.post("/platform/delete-documents")
@roles_required("superadmin")
def platform_delete_documents():
    """Delete every document of one organisation, or of all organisations."""
    from ..models import Client
    from ..services import purge

    f = request.form
    if (f.get("confirm_text") or "").strip().upper() != "DELETE":
        flash("Type DELETE to confirm.", "error")
        return redirect(url_for("web.platform_settings"))
    q = db.session.query(Document.id)
    scope_name = "all organisations"
    if f.get("org", "").isdigit():
        org = db.session.get(Client, int(f["org"])) or abort(404)
        q = q.filter(Document.client_id == org.id)
        scope_name = org.name
    status = f.get("status", "")
    if status == "finished":
        q = q.filter(Document.status.in_(["signed", "deposited", "deposit_failed", "declined", "expired",
                                          "cancelled", "failed"]))
    elif status == "drafts":
        q = q.filter(Document.status == "draft")
    ids = [i for (i,) in q]
    n = purge.delete_documents(ids, actor=current_user.email, reason=f"bulk delete: {scope_name}")
    flash(f"Deleted {n} document(s) from {scope_name}.", "success")
    return redirect(url_for("web.platform_settings"))

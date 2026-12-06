"""Contacts: the organisation's address book, used to fill in recipients."""
from __future__ import annotations

import csv
import io
import re

from flask import Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, or_

from .. import audit
from ..extensions import db
from ..models import Client, Contact, utcnow
from . import SENDERS, bp, check_owner, is_super, roles_required, scope, selected_org_id

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _org_id_for_write() -> int | None:
    return selected_org_id() if is_super() else current_user.client_id


def contacts_for(client_id: int | None, limit: int = 500) -> list[Contact]:
    if not client_id:
        return []
    return db.session.query(Contact).filter_by(client_id=client_id).order_by(
        Contact.documents_sent.desc(), Contact.name).limit(limit).all()


def _upsert(client_id: int, name: str, email: str, phone=None, company=None, notes=None) -> tuple[Contact, bool]:
    email = email.strip().lower()
    c = db.session.query(Contact).filter_by(client_id=client_id, email=email).one_or_none()
    created = c is None
    if created:
        c = Contact(client_id=client_id, email=email, name=name.strip()[:200], documents_sent=0)
        db.session.add(c)
    else:
        c.name = name.strip()[:200] or c.name
    c.phone = (phone or c.phone or None)
    c.company = (company or c.company or None)
    if notes is not None:
        c.notes = notes or None
    return c, created


@bp.route("/contacts", methods=["GET", "POST"])
@roles_required(*SENDERS)
def contacts():
    if request.method == "POST":
        oid = _org_id_for_write()
        f = request.form
        if not oid:
            flash("Choose an organisation first.", "error")
        elif len(f.get("name", "").strip()) < 2 or not EMAIL.match(f.get("email", "").strip()):
            flash("Enter a name and a valid e-mail.", "error")
        else:
            c, created = _upsert(oid, f["name"], f["email"], f.get("phone"), f.get("company"), f.get("notes"))
            audit.record("contact.saved", object_type="contact", object_id=c.email, client_id=oid)
            db.session.commit()
            flash(f"{c.name} {'added' if created else 'updated'}.", "success")
        return redirect(url_for("web.contacts", org=oid) if is_super() else url_for("web.contacts"))
    q = scope(db.session.query(Contact), Contact.client_id)
    term = request.args.get("q", "").strip()
    if term:
        like = f"%{term}%"
        q = q.filter(or_(Contact.name.ilike(like), Contact.email.ilike(like), Contact.company.ilike(like)))
    p = q.order_by(Contact.name).paginate(page=max(int(request.args.get("page", 1) or 1), 1), per_page=50,
                                          error_out=False)
    total = scope(db.session.query(func.count(Contact.id)), Contact.client_id).scalar()
    orgs = db.session.query(Client).order_by(Client.is_main.desc(), Client.name).all() if is_super() else []
    edit = None
    if request.args.get("edit", "").isdigit():
        edit = db.session.get(Contact, int(request.args["edit"]))
        if edit:
            check_owner(edit.client_id)
    return render_template("web/contacts.html", p=p, total=total, orgs=orgs, edit=edit, org_id=selected_org_id())


@bp.post("/contacts/<int:cid>/delete")
@roles_required(*SENDERS)
def contact_delete(cid):
    c = db.session.get(Contact, cid) or abort(404)
    check_owner(c.client_id)
    oid = c.client_id
    db.session.delete(c)
    audit.record("contact.deleted", object_type="contact", object_id=c.email, client_id=oid)
    db.session.commit()
    flash("Contact deleted.", "success")
    return redirect(url_for("web.contacts", org=oid) if is_super() else url_for("web.contacts"))


@bp.post("/contacts/import")
@roles_required(*SENDERS)
def contacts_import():
    oid = _org_id_for_write()
    up = request.files.get("csv")
    if not oid or not up or not up.filename:
        flash("Choose a CSV file" + ("" if oid else " and an organisation") + ".", "error")
        return redirect(request.referrer or url_for("web.contacts"))
    text = up.read(2_000_000).decode("utf-8-sig", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    added = updated = skipped = 0
    for raw in rows[:5000]:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        name, email = row.get("name") or row.get("full name") or "", row.get("email") or row.get("e-mail") or ""
        if len(name) < 2 or not EMAIL.match(email):
            skipped += 1
            continue
        _, created = _upsert(oid, name, email, row.get("phone"), row.get("company") or row.get("organisation"))
        added += created
        updated += not created
    audit.record("contact.imported", object_type="client", object_id=oid, client_id=oid,
                 details={"added": added, "updated": updated, "skipped": skipped})
    db.session.commit()
    flash(f"Imported: {added} new, {updated} updated, {skipped} skipped.", "success" if added or updated else "error")
    return redirect(url_for("web.contacts", org=oid) if is_super() else url_for("web.contacts"))


@bp.get("/contacts/export.csv")
@roles_required(*SENDERS)
def contacts_export():
    rows = scope(db.session.query(Contact), Contact.client_id).order_by(Contact.name).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "email", "phone", "company", "documents_sent", "last_used"])
    for c in rows:
        w.writerow([c.name, c.email, c.phone or "", c.company or "", c.documents_sent or 0,
                    c.last_used_at.isoformat() if c.last_used_at else ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=contacts-{utcnow():%Y%m%d}.csv"})

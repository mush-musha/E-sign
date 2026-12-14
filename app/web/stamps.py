"""Company stamp: one image per organisation; admins choose which users have stamp access."""
from __future__ import annotations

from flask import Response, abort, flash, redirect, render_template, request, url_for

from .. import audit
from ..errors import ApiError
from ..extensions import db
from ..models import Client, User
from ..services import stamps
from . import ADMINS, bp, check_owner, is_super, roles_required


def _org() -> Client:
    """The organisation whose stamp is managed: the admin's own; super admin: ?org= or the main one."""
    if not is_super():
        from flask_login import current_user

        return current_user.client or abort(404)
    oid = request.values.get("org", "")
    if oid.isdigit():
        return db.session.get(Client, int(oid)) or abort(404)
    return (db.session.query(Client).filter_by(is_main=True).first()
            or db.session.query(Client).order_by(Client.id).first() or abort(404))


def _people(org: Client) -> list[User]:
    q = db.session.query(User).filter(User.active.is_(True))
    if org.is_main:
        q = q.filter((User.client_id == org.id) | (User.client_id.is_(None)))
    else:
        q = q.filter(User.client_id == org.id)
    return q.order_by(User.can_stamp.desc(), User.name).all()


@bp.route("/settings/stamp", methods=["GET", "POST"])
@roles_required(*ADMINS)
def company_stamp():
    org = _org()
    args = {"org": org.id} if is_super() else {}
    if request.method == "POST":
        action = request.form.get("action")
        if action == "upload":
            up = request.files.get("stamp")
            try:
                stamps.save_for_org(org, up.read() if up and up.filename else b"")
                audit.record("org.stamp_uploaded", object_type="client", object_id=org.code, client_id=org.id)
                db.session.commit()
                flash("Company stamp saved.", "success")
            except ApiError as err:
                db.session.rollback()
                flash(err.message, "error")
        elif action == "remove":
            org.stamp_key = None
            audit.record("org.stamp_removed", object_type="client", object_id=org.code, client_id=org.id)
            db.session.commit()
            flash("The stamp was removed. Documents already signed keep their stamp.", "success")
        elif action == "access":
            chosen = set(request.form.getlist("can_stamp"))
            changed = []
            for u in _people(org):
                title = (request.form.get(f"title_{u.id}") or "").strip()[:120] or None
                want = str(u.id) in chosen
                if bool(u.can_stamp) != want:
                    changed.append(f"{u.email}: {'on' if want else 'off'}")
                u.can_stamp, u.job_title = want, title
            audit.record("org.stamp_access", object_type="client", object_id=org.code, client_id=org.id,
                         details={"changes": changed})
            db.session.commit()
            flash("Stamp access saved.", "success")
        return redirect(url_for("web.company_stamp", **args))
    return render_template("web/company_stamp.html", org=org, people=_people(org), args=args,
                           orgs=db.session.query(Client).order_by(Client.is_main.desc(), Client.name).all()
                           if is_super() else [])


@bp.get("/settings/stamp.png")
@roles_required(*ADMINS)
def company_stamp_image():
    img = stamps.image(_org()) or abort(404)
    return Response(img, mimetype="image/png", headers={"Cache-Control": "private, no-store"})


@bp.post("/users/<int:uid>/stamp-access")
@roles_required(*ADMINS)
def user_stamp_access(uid):
    u = db.session.get(User, uid) or abort(404)
    check_owner(u.client_id)
    u.can_stamp = not u.can_stamp
    audit.record("user.stamp_access", object_type="user", object_id=u.email, client_id=u.client_id,
                 details={"can_stamp": u.can_stamp})
    db.session.commit()
    org = u.client or db.session.query(Client).filter_by(is_main=True).first()
    note = "" if org and org.stamp_key else " Upload the company stamp in Settings › Company stamp."
    flash((f"{u.name} now adds the company stamp when signing." if u.can_stamp
           else f"{u.name} no longer adds the company stamp.") + (note if u.can_stamp else ""), "success")
    return redirect(request.referrer or url_for("web.users"))

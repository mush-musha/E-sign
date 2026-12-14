"""Invitations: an admin enters a name, e-mail and role; the person receives a link (valid 7 days)
to choose their own password. Links work once."""
from __future__ import annotations

import secrets

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .. import audit
from ..extensions import db
from ..models import User, utcnow
from ..services import mailer
from . import ADMINS, bp, check_owner, roles_required
from .password_reset import MIN_LENGTH, _fingerprint
from ..services import urls

INVITE_DAYS = 7


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="user-invite")


def make_token(user: User) -> str:
    return _serializer().dumps({"u": user.id, "f": _fingerprint(user)})


def read_token(token: str) -> User | None:
    try:
        data = _serializer().loads(token, max_age=INVITE_DAYS * 86400)
    except (BadSignature, SignatureExpired):
        return None
    user = db.session.get(User, data.get("u"))
    if user is None or not user.active or not user.invite_pending or data.get("f") != _fingerprint(user):
        return None
    return user


def invite_link(user: User) -> str:
    return urls.base_url() + url_for("web.invite_accept", token=make_token(user))


def send_invite(user: User, inviter: User | None) -> None:
    """(Re)send the invitation. A new random password invalidates any earlier link."""
    user.set_password(secrets.token_urlsafe(32))
    user.invited_at = utcnow()
    user.invited_by = inviter.email if inviter else None
    db.session.commit()
    org = user.client.name if user.client else "the CATICS-SIGN platform"
    who = inviter.name if inviter else "An administrator"
    mailer.send(to_email=user.email, to_name=user.name, subject=f"You're invited to {org}", template="notice",
                kind="user_invite", client=user.client, lang=user.language,
                heading=f"You're invited to {org}",
                paragraphs=[f"{who} has created an account for you ({user.role_label}).",
                            f"Choose your password to start. The link works once and expires in {INVITE_DAYS} days."],
                url=invite_link(user), button="Choose my password")


def create_invited(*, email: str, name: str, role: str, client_id: int | None, inviter: User,
                   job_title: str | None = None, can_stamp: bool = False) -> User:
    u = User(email=email, name=name or email, role=role, client_id=client_id,
             password_hash="!", invited_at=utcnow(), invited_by=inviter.email,
             job_title=job_title, can_stamp=can_stamp)
    db.session.add(u)
    audit.record("user.invited", object_type="user", object_id=email, client_id=client_id, details={"role": role})
    db.session.flush()
    send_invite(u, inviter)
    return u


def _pending_user(uid: int) -> User:
    u = db.session.get(User, uid)
    if u is None:
        from flask import abort

        abort(404)
    check_owner(u.client_id)
    return u


@bp.post("/users/<int:uid>/invite/resend")
@roles_required(*ADMINS)
def invite_resend(uid):
    u = _pending_user(uid)
    if not u.invite_pending:
        flash(f"{u.email} has already accepted the invitation.", "info")
    else:
        send_invite(u, current_user)
        audit.record("user.invite_resent", object_type="user", object_id=u.email, client_id=u.client_id, commit=True)
        flash(f"A new invitation was sent to {u.email}. Earlier links no longer work.", "success")
    return redirect(url_for("web.users"))


@bp.post("/users/<int:uid>/invite/cancel")
@roles_required(*ADMINS)
def invite_cancel(uid):
    u = _pending_user(uid)
    if not u.invite_pending:
        flash(f"{u.email} has already accepted the invitation; disable the user instead.", "error")
        return redirect(url_for("web.users"))
    from ..services import purge

    email, client_id = u.email, u.client_id
    purge.delete_rows(User.__table__, [u.id], null_refs=True)
    audit.record("user.invite_cancelled", object_type="user", object_id=email, client_id=client_id)
    db.session.commit()
    flash(f"The invitation for {email} was cancelled.", "success")
    return redirect(url_for("web.users"))


@bp.route("/invite/<token>", methods=["GET", "POST"])
def invite_accept(token):
    user = read_token(token)
    if user is None:
        flash("This invitation has expired, was replaced by a newer one, or was already used. "
              "Ask your administrator to send a new one.", "error")
        return redirect(url_for("web.login"))
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if len(name) < 2:
            flash("Enter your name.", "error")
        elif len(pw) < MIN_LENGTH:
            flash(f"Choose a password of at least {MIN_LENGTH} characters.", "error")
        elif pw != pw2:
            flash("The passwords do not match.", "error")
        else:
            user.name = name[:200]
            user.set_password(pw)
            user.invite_accepted_at = utcnow()
            audit.record("user.invite_accepted", actor_type="user", actor_id=str(user.id), object_type="user",
                         object_id=user.email, client_id=user.client_id)
            db.session.commit()
            flash("Your account is ready. Sign in with your e-mail and new password.", "success")
            return redirect(url_for("web.login", email=user.email))
    return render_template("web/invite_accept.html", user=user, min_length=MIN_LENGTH)

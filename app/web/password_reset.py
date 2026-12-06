"""Forgotten password: e-mail a one-time link (valid 1 hour) to set a new password."""
from __future__ import annotations

import hashlib
from datetime import timedelta

from flask import current_app, flash, g, redirect, render_template, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func

from .. import audit
from ..extensions import db
from ..models import AuditLog, User, utcnow
from ..services import mailer
from . import bp
from ..services import urls

TOKEN_HOURS = 1
MAX_PER_HOUR = 5
MIN_LENGTH = 10


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="password-reset")


def _fingerprint(user: User) -> str:
    """Changes when the password changes, so a link works only once."""
    return hashlib.sha256((user.password_hash or "").encode()).hexdigest()[:16]


def make_token(user: User) -> str:
    return _serializer().dumps({"u": user.id, "f": _fingerprint(user)})


def read_token(token: str) -> User | None:
    try:
        data = _serializer().loads(token, max_age=TOKEN_HOURS * 3600)
    except (BadSignature, SignatureExpired):
        return None
    user = db.session.get(User, data.get("u"))
    if user is None or not user.active or data.get("f") != _fingerprint(user):
        return None
    return user


@bp.route("/password/forgot", methods=["GET", "POST"])
def password_forgot():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        ref = hashlib.sha256(f"reset:{email}".encode()).hexdigest()[:32]
        recent = db.session.query(AuditLog).filter(AuditLog.action == "user.password_reset_requested",
                                                   AuditLog.object_id == ref,
                                                   AuditLog.created_at > utcnow() - timedelta(hours=1)).count()
        user = db.session.query(User).filter(func.lower(User.email) == email).one_or_none() if "@" in email else None
        if user is not None and user.active and recent < MAX_PER_HOUR:
            link = url_for("web.password_reset", token=make_token(user), _external=False)
            base = urls.base_url()
            mailer.send(to_email=user.email, to_name=user.name, subject="Reset your password", template="notice",
                        kind="password_reset", client=None, lang=user.language or getattr(g, "lang", None),
                        heading="Reset your password",
                        paragraphs=["We received a request to reset the password of your account.",
                                    f"The link works once and expires in {TOKEN_HOURS} hour. If you did not ask for "
                                    "it, ignore this e-mail: your password stays the same."],
                        url=f"{base}{link}", button="Choose a new password")
        audit.record("user.password_reset_requested", actor_type="public", object_type="user", object_id=ref,
                     details={"known": user is not None}, commit=True)
        # same answer either way: the page does not reveal which addresses have an account
        flash("If an account uses this address, we have sent a link to reset the password. Check your inbox.", "info")
        return redirect(url_for("web.login"))
    return render_template("web/password_forgot.html")


@bp.route("/password/reset/<token>", methods=["GET", "POST"])
def password_reset(token):
    user = read_token(token)
    if user is None:
        flash("This link has expired or was already used. Ask for a new one.", "error")
        return redirect(url_for("web.password_forgot"))
    if request.method == "POST":
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if len(pw) < MIN_LENGTH:
            flash(f"Choose a password of at least {MIN_LENGTH} characters.", "error")
        elif pw != pw2:
            flash("The passwords do not match.", "error")
        else:
            user.set_password(pw)
            if user.invite_pending:
                user.invite_accepted_at = utcnow()
            audit.record("user.password_reset", actor_type="user", actor_id=str(user.id), object_type="user",
                         object_id=user.id)
            db.session.commit()
            mailer.send(to_email=user.email, to_name=user.name, subject="Your password was changed", template="notice",
                        kind="password_changed", client=None, lang=user.language,
                        heading="Your password was changed",
                        paragraphs=["The password of your account was just changed with a reset link.",
                                    "If this wasn't you, contact your administrator straight away."])
            flash("Your password was changed. Sign in with the new one.", "success")
            return redirect(url_for("web.login"))
    return render_template("web/password_reset.html", user=user, min_length=MIN_LENGTH)

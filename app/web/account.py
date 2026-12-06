"""My account: profile, password and two-factor authentication."""
from __future__ import annotations

import re

from flask import Response, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import audit
from ..extensions import db
from ..models import User
from ..services import mailer, qr, twofa
from . import bp

EXEMPT = {"web.set_language", "web.account", "web.account_2fa_qr", "web.logout", "web.login", "web.login_verify", "static",
          "web.brand_css", "web.brand_logo", "web.favicon", "web.platform_image"}


def two_factor_required(user) -> bool:
    return not user.totp_enabled and two_factor_required_if_disabled(user)


@bp.before_app_request
def _enforce_2fa():
    """Users of an organisation that requires 2FA must set it up before using the console."""
    if not current_user or not current_user.is_authenticated:
        return None
    ep = request.endpoint or ""
    if ep in EXEMPT or not ep.startswith("web.") or request.path.startswith(("/s/", "/l/", "/v/")):
        return None
    if two_factor_required(current_user):
        flash("Your organisation requires two-step verification. Set it up to continue.", "info")
        return redirect(url_for("web.account"))
    return None


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    user = current_user
    recovery = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "profile":
            name = request.form.get("name", "").strip()
            if len(name) >= 2:
                user.name = name[:200]
            if request.form.get("language") in ("en", "fr"):
                user.language = request.form["language"]
                session["lang"] = user.language
            flash("Profile saved.", "success")
        elif action == "email":
            change_email(user)
        elif action == "password":
            if not user.check_password(request.form.get("current", "")):
                flash("Your current password is not correct.", "error")
            elif len(request.form.get("new", "")) < 10:
                flash("Choose a new password of at least 10 characters.", "error")
            elif request.form.get("new") != request.form.get("new2"):
                flash("The new passwords do not match.", "error")
            else:
                user.set_password(request.form["new"])
                audit.record("user.password_changed", object_type="user", object_id=user.id)
                flash("Password changed.", "success")
        elif action == "2fa_start":
            session["2fa_pending"] = twofa.new_secret()
        elif action == "2fa_cancel":
            session.pop("2fa_pending", None)
        elif action == "2fa_confirm":
            secret = session.get("2fa_pending")
            if secret and twofa.verify(secret, request.form.get("code", "")):
                user.totp_secret, user.totp_enabled = secret, True
                recovery = twofa.new_recovery_codes(user)
                session.pop("2fa_pending", None)
                audit.record("user.2fa_enabled", object_type="user", object_id=user.id)
                flash("Two-step verification is on.", "success")
            else:
                flash("That code is not correct. Check the time on your phone and try again.", "error")
        elif action == "2fa_disable":
            if two_factor_required_if_disabled(user):
                flash("Your organisation requires two-step verification; it can't be turned off.", "error")
            elif not user.check_password(request.form.get("password", "")) or \
                    not twofa.check(user, request.form.get("code", "")):
                flash("Password or code is not correct.", "error")
            else:
                user.totp_secret, user.totp_enabled, user.recovery_codes = None, False, None
                audit.record("user.2fa_disabled", object_type="user", object_id=user.id)
                flash("Two-step verification is off.", "success")
        elif action == "2fa_recovery":
            if user.totp_enabled and twofa.verify(user.totp_secret, request.form.get("code", "")):
                recovery = twofa.new_recovery_codes(user)
                audit.record("user.2fa_recovery_codes", object_type="user", object_id=user.id)
                flash("New recovery codes created. The old ones no longer work.", "success")
            else:
                flash("Enter the current code from your authenticator app.", "error")
        db.session.commit()
        if recovery is None:
            return redirect(url_for("web.account"))
    pending = session.get("2fa_pending")
    return render_template("web/account.html", user=user, pending=pending, recovery=recovery,
                           required=two_factor_required_if_disabled(user),
                           remaining=len(user.recovery_codes or []))


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def change_email(user) -> None:
    new = (request.form.get("email") or "").strip().lower()
    if not user.check_password(request.form.get("current", "")):
        flash("Your current password is not correct.", "error")
    elif not EMAIL_RE.match(new) or len(new) > 255:
        flash("Enter a valid e-mail address.", "error")
    elif new == user.email.lower():
        flash("That is already your e-mail address.", "info")
    elif db.session.query(User).filter(func.lower(User.email) == new, User.id != user.id).first():
        flash("Another user already has that e-mail address.", "error")
    else:
        old = user.email
        user.email = new
        audit.record("user.email_changed", object_type="user", object_id=user.id, client_id=user.client_id,
                     details={"from": old, "to": new})
        db.session.commit()
        for to, para in ((old, f"The sign-in e-mail of your account was changed to {new}."),
                         (new, f"This is now the sign-in e-mail of your account (it was {old}).")):
            mailer.send(to_email=to, to_name=user.name, subject="Your sign-in e-mail was changed", template="notice",
                        kind="email_changed", client=None, lang=user.language,
                        heading="Your sign-in e-mail was changed",
                        paragraphs=[para, "If this wasn't you, contact your administrator straight away."])
        flash(f"Your sign-in e-mail is now {new}. Use it the next time you sign in.", "success")


def is_default_admin(user) -> bool:
    """The account created on first start still uses the placeholder address."""
    return bool(user and user.is_authenticated and (user.email or "").lower().endswith((".local", "@example.com")))


@bp.app_context_processor
def _default_admin_notice():
    return {"default_admin": is_default_admin(current_user)}


def two_factor_required_if_disabled(user) -> bool:
    if user.is_superadmin:
        from ..models import Setting

        return Setting.get("superadmin_2fa", "0") == "1"
    return bool(user.client and user.client.require_2fa)


@bp.get("/account/2fa.svg")
@login_required
def account_2fa_qr():
    secret = session.get("2fa_pending")
    if not secret:
        abort(404)
    data = qr.svg(twofa.provisioning_uri(secret, current_user.email), box=8)
    return Response(data, mimetype="image/svg+xml", headers={"Cache-Control": "no-store"})


@bp.get("/lang/<code>")
def set_language(code):
    """Switch the interface language (remembered for the browser and the signed-in user)."""
    from flask import session

    from .. import i18n

    if code not in i18n.LANGUAGES:
        abort(404)
    session["lang"] = code
    if current_user.is_authenticated:
        current_user.language = code
        db.session.commit()
    token = request.args.get("r", "")
    if token:
        from ..services import agreements

        r = agreements.by_token(token)
        if r is not None:
            r.language = code
            db.session.commit()
    nxt = request.args.get("next", "")
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("web.home"))

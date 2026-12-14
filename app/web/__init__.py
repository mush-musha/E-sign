"""Console (multi-tenant), interactive BI, signing ceremony and public pages."""
from __future__ import annotations

import secrets
from functools import wraps

from flask import Blueprint, abort, flash, has_request_context, redirect, request, session, url_for
from flask_login import current_user

bp = Blueprint("web", __name__, template_folder="../templates")

SUPER = "superadmin"
ADMINS = ("superadmin", "org_admin")
SENDERS = ("superadmin", "org_admin", "sender")
READERS = ("superadmin", "org_admin", "sender", "analyst", "auditor")
AUDIT = ("superadmin", "org_admin", "auditor")


# --------------------------------------------------------------------------- CSRF
def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


@bp.before_app_request
def _csrf_protect():
    if request.method == "POST" and not request.path.startswith("/api/"):
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("_csrf", "")):
            flash("Your session expired. Please try again.", "error")
            return redirect(request.referrer or url_for("web.dashboard"))
    return None


@bp.before_app_request
def _org_must_be_active():
    """Users of a suspended / pending organisation are signed out."""
    if has_request_context() and current_user and current_user.is_authenticated and not current_user.is_superadmin:
        org = current_user.client
        if org is None or not org.is_operational:
            from flask_login import logout_user

            logout_user()
            flash("Your organisation is not active. Contact the platform administrator.", "error")
            return redirect(url_for("web.login"))
    return None


@bp.app_context_processor
def _inject():
    from ..extensions import db
    from ..models import Alert

    if not has_request_context():
        return {}
    alerts = 0
    if current_user and current_user.is_authenticated:
        q = db.session.query(Alert).filter_by(acknowledged=False)
        if not current_user.is_superadmin:
            q = q.filter(Alert.client_id == current_user.client_id)
        alerts = q.count()
    from flask import g

    from .. import i18n

    lang = getattr(g, "lang", "en") or "en"
    return {"csrf_token": csrf_token, "open_alerts": alerts, "is_super": is_super(), "platform": platform_brand(),
            "lang": lang, "languages": i18n.LANGUAGES, "t": lambda s: i18n.translate(s, lang),
            "js_i18n": i18n.js_strings(lang) if lang != "en" else {}}


def platform_brand() -> dict:
    """Platform name, tagline and uploaded logo / icon (Settings › Platform › Branding)."""
    from ..extensions import db
    from ..models import Setting

    rows = dict(db.session.query(Setting.key, Setting.value).filter(Setting.key.in_(
        ["platform_name", "platform_tagline", "platform_logo_key", "platform_icon_key", "platform_brand_v"])).all())
    return {"name": rows.get("platform_name") or "CATICS-SIGN",
            "tagline": rows.get("platform_tagline") or "E-signature platform",
            "logo": bool(rows.get("platform_logo_key")), "icon": bool(rows.get("platform_icon_key")),
            "favicon": bool(rows.get("platform_icon_key") or rows.get("platform_logo_key")),
            "v": rows.get("platform_brand_v") or "0"}


# --------------------------------------------------------------------------- access helpers
def roles_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for("web.login", next=request.path))
            if current_user.role not in roles:
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return deco


def is_super() -> bool:
    return bool(has_request_context() and current_user and current_user.is_authenticated and current_user.is_superadmin)


def selected_org_id() -> int | None:
    """The organisation the page is about: the user's own, or (super admin) the ?org= filter."""
    if not is_super():
        return current_user.client_id
    v = request.args.get("org") or request.args.get("client") or request.form.get("org") or ""
    return int(v) if str(v).isdigit() else None


def scope(query, column):
    """Restrict a query to the user's organisation (super admins see all, or one via ?org=)."""
    org = selected_org_id()
    return query.filter(column == org) if org else query


def check_owner(client_id: int | None) -> None:
    """404 when a non-super user touches another organisation's object."""
    if not is_super() and client_id != current_user.client_id:
        abort(404)


from . import account, bi, branding, contacts, filters, home, integrations, invites, links, stamps, orgs, password_reset, privacy, sending, settings, signing, views, wizard  # noqa: E402,F401

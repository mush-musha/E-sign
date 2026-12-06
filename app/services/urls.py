"""The public web address used in e-mails, signed PDFs (QR codes), API answers and webhooks.

Chosen in this order:
1. the address set by the super admin in Settings › Platform ("public_base_url_override");
2. the address signed-in console users are actually using ("public_base_url_seen"), so a new domain
   is picked up automatically after someone signs in on it;
3. PUBLIC_BASE_URL from the environment.
Only signed-in requests are learned from, so a forged Host header can't redirect links (phishing).
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from flask import current_app, has_request_context, request

OVERRIDE = "public_base_url_override"
SEEN = "public_base_url_seen"
_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")


def clean(url: str | None) -> str:
    url = (url or "").strip().rstrip("/")
    return url if _URL_RE.match(url) else ""


def _is_local(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if host in ("localhost", "") or host.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(host)
        return True  # bare IP addresses are never preferred over a domain
    except ValueError:
        return False


def _setting(key: str) -> str:
    from ..models import Setting

    try:
        return clean(Setting.get(key))
    except Exception:  # noqa: BLE001 – tables not created yet
        return ""


def base_url() -> str:
    """Address without trailing slash, e.g. https://sign.example.com."""
    cfg_url = clean(current_app.config.get("PUBLIC_BASE_URL")) or "http://localhost:8000"
    override = _setting(OVERRIDE)
    if override:
        return override
    seen = _setting(SEEN)
    if seen and (not _is_local(seen) or _is_local(cfg_url)):
        return seen
    return cfg_url


def source() -> str:
    if _setting(OVERRIDE):
        return "set in Settings"
    seen = _setting(SEEN)
    cfg_url = clean(current_app.config.get("PUBLIC_BASE_URL")) or "http://localhost:8000"
    if seen and seen == base_url() and seen != cfg_url:
        return "detected from the address you use"
    return "PUBLIC_BASE_URL setting"


def learn_from_request() -> None:
    """Remember the address of a signed-in console request when it differs from the stored one."""
    if not has_request_context() or _setting(OVERRIDE):
        return
    current = clean(request.host_url)
    if not current or current == _setting(SEEN):
        return
    seen = _setting(SEEN)
    # a domain replaces anything; a local/IP address only replaces another local one
    if _is_local(current) and seen and not _is_local(seen):
        return
    from ..extensions import db
    from ..models import Setting

    Setting.put(SEEN, current)
    db.session.commit()
    current_app.logger.info("public address is now %s", current)


def init_app(app) -> None:
    @app.after_request
    def _learn(resp):
        try:
            from flask_login import current_user

            if resp.status_code < 400 and request.method == "GET" and current_user and \
                    current_user.is_authenticated and not request.path.startswith(("/static", "/api/")):
                learn_from_request()
        except Exception:  # noqa: BLE001
            current_app.logger.exception("could not record the public address")
        return resp

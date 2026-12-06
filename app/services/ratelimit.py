"""Rate limiting shared by every web worker (counters in the database, fixed one-minute windows).

Limits (per minute, change with environment variables):
* API, per organisation:            RATE_LIMIT_API (600); signing calls RATE_LIMIT_API_SIGN (120)
* API without a key, per IP:        RATE_LIMIT_API_PUBLIC (60)   – token, verify
* public pages that do work, per IP: RATE_LIMIT_PUBLIC (30)       – verify upload, registration,
                                     signing-page actions, sign links, "Your data", password reset
Exceeding a limit answers 429 with a Retry-After header. Set RATE_LIMITS_ENABLED=false to turn off.
"""
from __future__ import annotations

import time

from flask import current_app, jsonify, request
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from ..errors import ApiError
from ..extensions import db
from ..models import RateCounter


def _window() -> int:
    return int(time.time() // 60)


def hit(key: str, limit: int) -> int:
    """Count one request; returns seconds to wait when over the limit (0 = allowed)."""
    if not current_app.config.get("RATE_LIMITS_ENABLED", True) or limit <= 0:
        return 0
    w = _window()
    key = key[:200]
    try:
        n = db.session.execute(update(RateCounter).where(RateCounter.key == key, RateCounter.window == w)
                               .values(count=RateCounter.count + 1)).rowcount
        if not n:
            db.session.add(RateCounter(key=key, window=w, count=1))
            try:
                db.session.flush()
            except IntegrityError:  # another worker created it first
                db.session.rollback()
                db.session.execute(update(RateCounter).where(RateCounter.key == key, RateCounter.window == w)
                                   .values(count=RateCounter.count + 1))
        count = db.session.query(RateCounter.count).filter_by(key=key, window=w).scalar() or 0
        db.session.commit()
    except Exception:  # noqa: BLE001 – never block traffic because the counter failed
        db.session.rollback()
        current_app.logger.exception("rate limit counter failed")
        return 0
    if count > limit:
        return 60 - int(time.time() % 60) + 1
    return 0


def cleanup() -> int:
    """Delete counters older than an hour (worker)."""
    n = db.session.query(RateCounter).filter(RateCounter.window < _window() - 60).delete()
    db.session.commit()
    return n


def client_ip() -> str:
    return request.remote_addr or "?"


def too_many(wait: int, api: bool):
    if api:
        err = ApiError("RATE_LIMITED", "Too many requests; slow down and try again shortly.", 429)
        resp = jsonify(err.to_dict())
    else:
        resp = current_app.response_class(
            "<!doctype html><title>Too many requests</title><p style='font-family:sans-serif;margin:3em'>"
            "Too many requests from your connection. Please wait a minute and try again.</p>",
            mimetype="text/html")
    resp.status_code = 429
    resp.headers["Retry-After"] = str(wait)
    return resp


PUBLIC_PREFIXES = ("/verify", "/register", "/s/", "/l/", "/privacy", "/password/")


def init_app(app) -> None:
    @app.before_request
    def _limit_public():
        path = request.path
        cfg = app.config
        if path.startswith("/api/"):
            # requests without an API key are limited per IP; with a key, per organisation (require_client)
            if not request.headers.get("Authorization"):
                wait = hit(f"apipub:{client_ip()}", int(cfg.get("RATE_LIMIT_API_PUBLIC", 60)))
                if wait:
                    return too_many(wait, api=True)
            return None
        if request.method == "POST" and path.startswith(PUBLIC_PREFIXES):
            wait = hit(f"pub:{client_ip()}", int(cfg.get("RATE_LIMIT_PUBLIC", 30)))
            if wait:
                return too_many(wait, api=False)
        return None


def check_api_client(client_id: int) -> None:
    """Called after API authentication. Raises ApiError(429) when over the organisation's limit."""
    cfg = current_app.config
    heavy = request.method == "POST" and "/documents/sign" in request.path
    limit = int(cfg.get("RATE_LIMIT_API_SIGN", 120) if heavy else cfg.get("RATE_LIMIT_API", 600))
    wait = hit(f"api{'sign' if heavy else ''}:{client_id}", limit)
    if wait:
        err = ApiError("RATE_LIMITED", f"Too many requests for this organisation; retry in {wait} seconds.", 429)
        err.retry_after = wait
        raise err

"""CATICS-SIGN – electronic signature platform."""
import logging
import os

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from .config import Config
from .errors import ApiError
from .extensions import db, login_manager


def platform_language() -> str:
    """Default language of the platform (Settings › Platform › General)."""
    from .models import Setting

    try:
        return Setting.get("default_language") or "en"
    except Exception:  # noqa: BLE001 – before the database exists
        return "en"


def create_app(config_object: type | None = None, **overrides) -> Flask:
    app = Flask(__name__)
    app.config.from_object(config_object or Config)
    app.config.update(overrides)
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("postgresql"):
        # Every session works in UTC so day-based statistics never shift with the server's time zone.
        opts = dict(app.config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})
        opts.setdefault("connect_args", {"options": "-c timezone=utc"})
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = opts

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not app.config.get("ENCRYPTION_KEY") and not app.config.get("TESTING"):
        app.logger.warning(
            "ENCRYPTION_KEY is not set: personal data and documents are encrypted with a key derived from "
            "SECRET_KEY. Set ENCRYPTION_KEY before going live - changing SECRET_KEY would make stored data unreadable."
        )

    db.init_app(app)
    login_manager.init_app(app)

    from .services import jobs

    jobs.init_app(app)
    from .services import alerts, ratelimit

    alerts.init_app(app)
    ratelimit.init_app(app)
    from .services import urls

    urls.init_app(app)

    from . import models  # noqa: F401  (register models)
    from .api import bp as api_bp
    from .cli import register_cli
    from .web import bp as web_bp

    if app.config.get("TRUST_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    if str(app.config.get("PUBLIC_BASE_URL", "")).startswith("https://"):
        app.config.setdefault("SESSION_COOKIE_SECURE", True)
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["REMEMBER_COOKIE_SECURE"] = True
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    app.config["SESSION_COOKIE_HTTPONLY"] = True

    app.register_blueprint(api_bp, url_prefix="/api/v1")
    app.register_blueprint(web_bp)
    register_cli(app)

    @login_manager.user_loader
    def load_user(user_id: str):
        return db.session.get(models.User, int(user_id))

    @app.errorhandler(ApiError)
    def handle_api_error(err: ApiError):
        resp = jsonify(err.to_dict())
        resp.status_code = err.http_status
        if err.http_status == 429:
            resp.headers["Retry-After"] = str(getattr(err, "retry_after", 60))
        return resp

    @app.errorhandler(RequestEntityTooLarge)
    def handle_too_large(err):
        body = {"status": "error", "error": {"code": "FILE_TOO_LARGE", "message": "Request body is too large."}}
        if request.path.startswith("/api/"):
            return jsonify(body), 413
        return err

    @app.errorhandler(HTTPException)
    def handle_http(err: HTTPException):
        if request.path.startswith("/api/"):
            code = {401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND"}.get(err.code, "HTTP_ERROR")
            return jsonify({"status": "error", "error": {"code": code, "message": err.description}}), err.code
        return err

    @app.before_request
    def choose_language():
        from flask import g, session
        from flask_login import current_user

        from . import i18n

        g.lang = None
        asked = request.args.get("lang")
        if asked in i18n.LANGUAGES:
            session["lang"] = asked
        if current_user and current_user.is_authenticated and current_user.language in i18n.LANGUAGES \
                and not asked:
            g.lang = current_user.language
        g.lang = g.lang or session.get("lang") or i18n.pick(request.headers.get("Accept-Language")) \
            or platform_language()

    @app.after_request
    def translate_page(resp):
        from flask import g

        from . import i18n

        lang = getattr(g, "lang", "en") or "en"
        if lang != "en" and resp.mimetype == "text/html" and not resp.direct_passthrough:
            resp.set_data(i18n.translate_html(resp.get_data(as_text=True), lang))
        return resp

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if app.config.get("SESSION_COOKIE_SECURE"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if not request.path.startswith("/api/"):
            resp.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
            )
        return resp

    return app

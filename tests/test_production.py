"""Production readiness: login throttling, HTTPS cookies/HSTS, worker heartbeat, system health, backups view."""
import os

from app import create_app
from app.extensions import db
from app.models import Setting
from app.services import scheduler

from .test_features_v3 import _tok
from .test_tenancy import login


def test_login_is_throttled_after_repeated_failures(app):
    app.config["LOGIN_MAX_FAILURES"] = 3
    c = app.test_client()
    for _ in range(3):
        r = c.post("/login", data={"_csrf": _tok(c, "/login"), "email": "admin@test.local", "password": "wrong"})
        assert r.status_code == 200
    r = c.post("/login", data={"_csrf": _tok(c, "/login"), "email": "admin@test.local", "password": "password1234"})
    assert r.status_code == 429 and b"Too many failed sign-ins" in r.data


def test_https_settings_add_secure_cookies_and_hsts(app):
    secure = create_app(SQLALCHEMY_DATABASE_URI=app.config["SQLALCHEMY_DATABASE_URI"], TESTING=True,
                        PUBLIC_BASE_URL="https://sign.example.tg", SECRET_KEY="x" * 40, TRUST_PROXY=True)
    assert secure.config["SESSION_COOKIE_SECURE"] is True
    with secure.app_context():
        r = secure.test_client().get("/api/v1/health")
    assert "max-age" in r.headers.get("Strict-Transport-Security", "")


def test_worker_heartbeat_and_health_page(app, tmp_path):
    scheduler.tick()
    assert Setting.get("worker_heartbeat")
    (tmp_path / "db-20261202-010000.sql.gz").write_bytes(b"x" * 10)
    (tmp_path / "last_backup.txt").write_text("2026-12-02T01:00:00+00:00")
    app.config["BACKUP_DIR"] = str(tmp_path)
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    page = su.get("/settings/health").get_data(as_text=True)
    assert "System health" in page and "Background worker" in page and "db-20261202-010000.sql.gz" in page
    assert "Super admin password" in page and "Signing certificate" in page
    assert su.get("/settings/sms").status_code == 200


def test_production_files_present():
    root = os.path.join(os.path.dirname(__file__), "..")
    for f in ("docker-compose.prod.yml", "docker/Caddyfile", "docker/backup.sh", "scripts/restore.sh",
              ".env.production.example", "DEPLOY.md"):
        assert os.path.exists(os.path.join(root, f)), f

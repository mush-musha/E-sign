"""System health and go-live checklist (Settings › Platform › System health)."""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app

from ..extensions import db
from ..models import Alert, Setting, User, _aware, utcnow

OK, WARN, BAD, INFO = "ok", "warn", "bad", "info"


def _age(iso: str | None):
    if not iso:
        return None
    try:
        return utcnow() - _aware(datetime.fromisoformat(iso.strip()))
    except ValueError:
        return None


def _hours(td) -> str:
    h = td.total_seconds() / 3600
    return f"{int(td.total_seconds() // 60)} min" if h < 1 else (f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} days")


def backups() -> dict:
    root = Path(current_app.config.get("BACKUP_DIR") or "/backups")
    info = {"dir": str(root), "readable": root.is_dir(), "last": None, "files": [], "size": 0}
    if not info["readable"]:
        return info
    stamp = root / "last_backup.txt"
    if stamp.exists():
        info["last"] = stamp.read_text().strip()
    for f in sorted(root.glob("*.gz"), key=lambda p: p.stat().st_mtime, reverse=True):
        info["files"].append({"name": f.name, "size": f.stat().st_size,
                              "at": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)})
        info["size"] += f.stat().st_size
    return info


def checks() -> list[dict]:
    cfg = current_app.config
    out = []

    def add(group, name, status, detail, fix=None):
        out.append({"group": group, "name": name, "status": status, "detail": detail, "fix": fix})

    # ---------------------------------------------------------------- running
    from . import pki

    try:
        pki.ping_db()
        pg = pki.db_is_postgres()
        add("Running", "Database", OK if pg else WARN, "PostgreSQL is reachable" if pg else "SQLite (development only)",
            None if pg else "Run with Docker Compose, which uses PostgreSQL.")
    except Exception as exc:  # noqa: BLE001
        add("Running", "Database", BAD, f"Not reachable: {exc}", "Check that the db container is running.")
    age = _age(Setting.get("worker_heartbeat"))
    if age is None:
        add("Running", "Background worker", BAD, "Never seen",
            "Start the worker container: docker compose up -d worker. It sends scheduled documents, reminders "
            "and retries.")
    else:
        status = OK if age.total_seconds() < 300 else (WARN if age.total_seconds() < 1800 else BAD)
        add("Running", "Background worker", status, f"Last run {_hours(age)} ago",
            None if status == OK else "Restart it: docker compose restart worker")
    store = cfg.get("STORAGE_DIR") or "."
    try:
        du = shutil.disk_usage(store if os.path.isdir(store) else ".")
        free = du.free / du.total * 100
        status = OK if free > 20 else (WARN if free > 10 else BAD)
        add("Running", "Disk space", status, f"{du.free / 1e9:.1f} GB free ({free:.0f} %)",
            None if status == OK else "Free some space or enlarge the disk before it fills up.")
    except OSError as exc:
        add("Running", "Disk space", WARN, str(exc))
    open_alerts = db.session.query(Alert).filter_by(acknowledged=False).count()
    add("Running", "Open alerts", OK if not open_alerts else WARN, f"{open_alerts} open",
        None if not open_alerts else "Review them under Alerts.")

    # ---------------------------------------------------------------- data safety
    b = backups()
    if not b["readable"]:
        add("Data safety", "Backups", BAD, "No backup folder found",
            "Start the backup service (docker-compose.prod.yml) – it saves the database and documents every night.")
    else:
        bage = _age(b["last"])
        if bage is None:
            add("Data safety", "Backups", BAD, "No backup yet",
                "Run one now: docker compose exec backup /usr/local/bin/backup.sh")
        else:
            status = OK if bage.total_seconds() < 26 * 3600 else (WARN if bage.total_seconds() < 72 * 3600 else BAD)
            add("Data safety", "Backups", status,
                f"Last backup {_hours(bage)} ago · {len(b['files'])} files · {b['size'] / 1e6:.0f} MB",
                None if status == OK else "Check the backup container logs: docker compose logs backup")
    add("Data safety", "Encryption key", OK if cfg.get("ENCRYPTION_KEY") else BAD,
        "Set" if cfg.get("ENCRYPTION_KEY") else "Missing – passwords and secrets use a key derived from SECRET_KEY",
        None if cfg.get("ENCRYPTION_KEY") else "Set ENCRYPTION_KEY in .env (keep a copy offline: without it the "
                                                "encrypted data cannot be read).")

    # ---------------------------------------------------------------- security
    https = str(cfg.get("PUBLIC_BASE_URL", "")).startswith("https://")
    add("Security", "HTTPS", OK if https else WARN, cfg.get("PUBLIC_BASE_URL"),
        None if https else "Put the platform on a domain with HTTPS (docker-compose.prod.yml + Caddy) and set "
                            "PUBLIC_BASE_URL=https://your-domain.")
    default_secret = cfg.get("SECRET_KEY") in ("dev-secret-change-me", "", None) or len(cfg.get("SECRET_KEY", "")) < 32
    add("Security", "Secret key", BAD if default_secret else OK, "Default or short" if default_secret else "Set",
        "Set SECRET_KEY in .env to a long random value: python3 -c \"import secrets; print(secrets.token_urlsafe(48))\""
        if default_secret else None)
    weak = [u.email for u in db.session.query(User).filter_by(role="superadmin", active=True)
            if u.check_password(cfg.get("ADMIN_PASSWORD") or "admin12345") or u.check_password("admin12345")]
    add("Security", "Super admin password", BAD if weak else OK,
        "Still the initial password: " + ", ".join(weak) if weak else "Changed",
        "Change it under My account." if weak else None)
    supers = db.session.query(User).filter_by(role="superadmin", active=True).all()
    without = [u.email for u in supers if not u.totp_enabled]
    add("Security", "Two-step verification for super admins", OK if not without else WARN,
        "All super admins use it" if not without else "Off for: " + ", ".join(without),
        None if not without else "Turn it on under My account, then require it in Platform settings.")
    add("Security", "Debug codes", BAD if cfg.get("OTP_DEBUG") else OK,
        "OTP_DEBUG is on – identity codes appear in API responses" if cfg.get("OTP_DEBUG") else "Off",
        "Set OTP_DEBUG=false" if cfg.get("OTP_DEBUG") else None)

    # ---------------------------------------------------------------- signing
    cert = pki.current_certificate()
    if cert is None:
        add("Signing", "Signing certificate", BAD, "None loaded",
            "Mount the PKCS#12 file from your trust service provider at SIGNING_P12_PATH and reload it.")
    else:
        days = (_aware(cert.valid_to) - utcnow()).days
        dev = "dev" in (cert.issuer or "").lower() or "development" in (cert.issuer or "").lower()
        status = BAD if days < 7 else (WARN if dev or days < 60 else OK)
        add("Signing", "Signing certificate", status,
            f"{'Development certificate – not trusted outside this platform. ' if dev else ''}Expires in {days} days",
            "Buy a certificate from a qualified trust service provider and load it (see DEPLOY.md)." if dev else
            ("Renew it before it expires." if days < 60 else None))
    from . import ltv

    url, lvl = ltv.tsa_url(), ltv.level()
    add("Signing", "Trusted timestamps", OK if url else WARN,
        url or "No timestamp authority – signatures use the server clock",
        None if url else "Choose a timestamp authority under Settings › Timestamps & long-term validity.")
    lta_ok = bool(url) and lvl == "LTA"
    add("Signing", "Long-term validation (PAdES B-LTA)", OK if lta_ok else WARN,
        "On – validation data and an archive timestamp are embedded" if lta_ok else
        ("Off – signatures may show as unknown once the certificate expires" if url else "Needs a timestamp authority"),
        None if lta_ok else "Set the level to Long-term under Settings › Timestamps & long-term validity.")
    if url:
        st = ltv.stats()
        add("Signing", "Archive timestamps", OK if not st.get("renewSoon") else WARN,
            f"{st.get('renewSoon', 0)} document(s) to renew within a year",
            "The worker renews them automatically; check Alerts if it keeps failing." if st.get("renewSoon") else None)

    # ---------------------------------------------------------------- messages
    from . import mailer, sms

    server = mailer.server_for(None)
    add("Messages", "E-mail delivery", OK if server else BAD,
        f"{server['host']}:{server['port']}" if server else "No mail server – e-mails stay in the outbox",
        None if server else "Set it under Settings › Mail server.")
    sc = sms.config()
    add("Messages", "SMS & WhatsApp", INFO if sc is None else (WARN if sc.provider == "log" else OK),
        "Off" if sc is None else ("Test mode – nothing is sent" if sc.provider == "log" else sc.provider),
        None if sc is None or sc.provider != "log" else "Choose a provider under Settings › SMS & WhatsApp.")
    return out


def summary(items: list[dict]) -> dict:
    return {k: sum(1 for i in items if i["status"] == k) for k in (OK, WARN, BAD, INFO)}

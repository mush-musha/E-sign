"""Application configuration, read from environment variables."""
import os


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL", "postgresql+psycopg2://catics:catics@localhost:5432/catics_sign"
    )
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}

    # Fernet key used to encrypt personal data and stored documents at rest (NFR-SEC-04).
    ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "")

    # Storage for documents (encrypted files) – a Docker volume in production.
    STORAGE_DIR = os.getenv("STORAGE_DIR", "/data/documents")
    MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))  # FR-SUB-03
    MAX_CONTENT_LENGTH = (MAX_UPLOAD_MB * 4 // 3 + 2) * 1024 * 1024  # room for Base64 bodies
    MAX_BATCH = int(os.getenv("MAX_BATCH", "100"))  # FR-SUB-07

    # Signing certificate (PKCS#12). In production this is replaced by an HSM/PKCS#11 signer.
    SIGNING_P12_PATH = os.getenv("SIGNING_P12_PATH", "/data/pki/signer.p12")
    SIGNING_P12_PASSWORD = os.getenv("SIGNING_P12_PASSWORD", "changeit")
    CERT_VOLUME_TOTAL = int(os.getenv("CERT_VOLUME_TOTAL", "10000"))  # purchased signature volume
    CERT_ALERT_PERCENT = int(os.getenv("CERT_ALERT_PERCENT", "10"))  # FR-CRT-06
    CERT_EXPIRY_ALERT_DAYS = int(os.getenv("CERT_EXPIRY_ALERT_DAYS", "30"))

    # RFC 3161 time-stamping authority (FR-SIG-03).
    TSA_URL = os.getenv("TSA_URL", "")
    REQUIRE_TIMESTAMP = _bool("REQUIRE_TIMESTAMP", False)
    TSA_USERNAME = os.getenv("TSA_USERNAME", "")
    TSA_PASSWORD = os.getenv("TSA_PASSWORD", "")
    # LTA (default): embed validation data + archive timestamp; T: timestamp only; B: none.
    SIGNATURE_LEVEL = os.getenv("SIGNATURE_LEVEL", "LTA")
    # Renew archive timestamps this many days before the TSA certificate expires.
    LTV_RENEW_DAYS = int(os.getenv("LTV_RENEW_DAYS", "365"))
    # PEM bundle of extra trusted roots (e.g. your national CA or your TSA's root).
    EXTRA_TRUST_ROOTS = os.getenv("EXTRA_TRUST_ROOTS", "")

    # Public base URL – used in QR codes and verification links.
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")

    # API access tokens (OAuth2 client-credentials style).
    TOKEN_TTL_SECONDS = int(os.getenv("TOKEN_TTL_SECONDS", "3600"))

    # Deposit retries (FR-DEP-05).
    DEPOSIT_MAX_ATTEMPTS = int(os.getenv("DEPOSIT_MAX_ATTEMPTS", "5"))
    DEPOSIT_BACKOFF_SECONDS = float(os.getenv("DEPOSIT_BACKOFF_SECONDS", "2"))
    BACKGROUND_WORKERS = int(os.getenv("BACKGROUND_WORKERS", "4"))
    MESSAGE_WORKERS = int(os.getenv("MESSAGE_WORKERS", "3"))  # threads that only send e-mails and SMS
    # Run background jobs inline (tests).
    BACKGROUND_INLINE = _bool("BACKGROUND_INLINE", False)

    # Signatory OTP consent (FR-IDV-02). OTP_DEBUG returns the code in API responses – never in production.
    OTP_TTL_SECONDS = int(os.getenv("OTP_TTL_SECONDS", "300"))
    OTP_MAX_ATTEMPTS = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))
    OTP_DEBUG = _bool("OTP_DEBUG", False)

    # E-mail (agreements, reminders, registration). Without SMTP_HOST mails stay in the console outbox.
    SMTP_HOST = os.getenv("SMTP_HOST", "")
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    SMTP_STARTTLS = _bool("SMTP_STARTTLS", True)
    SMTP_SSL = _bool("SMTP_SSL", False)
    MAIL_FROM = os.getenv("MAIL_FROM", "no-reply@catics-sign.local")
    MAIL_FROM_NAME = os.getenv("MAIL_FROM_NAME", "CATICS-SIGN")

    # Organisation self-registration: open | approval | closed (default; the super admin can change it).
    REGISTRATION_MODE = os.getenv("REGISTRATION_MODE", "approval")
    # Agreements
    AGREEMENT_DEFAULT_EXPIRY_DAYS = int(os.getenv("AGREEMENT_DEFAULT_EXPIRY_DAYS", "30"))
    SCHEDULER_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "20"))

    # Google Drive integration (OAuth client of type "Web application"; Drive API enabled).
    GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
    GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "")  # default: PUBLIC_BASE_URL/integrations/google-drive/callback

    # Production: behind a reverse proxy (Caddy / nginx) that sets X-Forwarded-For / -Proto.
    TRUST_PROXY = _bool("TRUST_PROXY", False)
    BACKUP_DIR = os.getenv("BACKUP_DIR", "/backups")  # read-only view of the backup volume (health page)
    # Rate limits per minute (see services/ratelimit.py)
    RATE_LIMITS_ENABLED = _bool("RATE_LIMITS_ENABLED", True)
    RATE_LIMIT_API = int(os.getenv("RATE_LIMIT_API", "600"))
    RATE_LIMIT_API_SIGN = int(os.getenv("RATE_LIMIT_API_SIGN", "120"))
    RATE_LIMIT_API_PUBLIC = int(os.getenv("RATE_LIMIT_API_PUBLIC", "60"))
    RATE_LIMIT_PUBLIC = int(os.getenv("RATE_LIMIT_PUBLIC", "30"))
    # Monitoring: optional Sentry error tracking (pip package sentry-sdk is installed).
    SENTRY_DSN = os.getenv("SENTRY_DSN", "")
    SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", "production")
    # Data protection: days a person has to wait before an erasure request is carried out
    # (lets the organisation object, e.g. legal hold), and the export link lifetime.
    # The platform owner's own organisation, created by `flask init-db`.
    MAIN_ORG_NAME = os.getenv("MAIN_ORG_NAME", "CATICS")
    MAIN_ORG_CODE = os.getenv("MAIN_ORG_CODE", "CATICS")
    ERASURE_GRACE_DAYS = int(os.getenv("ERASURE_GRACE_DAYS", "30"))
    LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "8"))  # per e-mail or IP address, per 15 minutes

    # Initial admin account created by `flask init-db`.
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@catics.local")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin12345")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _bool("SESSION_COOKIE_SECURE", False)

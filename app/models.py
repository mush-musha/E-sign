"""Database models – see URS section 9 (data requirements)."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from flask_login import UserMixin
from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from werkzeug.security import check_password_hash, generate_password_hash

from .extensions import db
from .security import EncryptedString


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class DocumentStatus:
    RECEIVED = "received"
    AWAITING = "awaiting_signature"  # waiting for the signatory's OTP consent
    PROCESSING = "processing"
    SIGNED = "signed"
    FAILED = "failed"
    DEPOSITED = "deposited"
    DEPOSIT_FAILED = "deposit_failed"
    OUT_FOR_SIGNATURE = "out_for_signature"  # agreement sent to recipients
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    SCHEDULED = "scheduled"  # agreement waiting for its send date
    DRAFT = "draft"  # being prepared in the send wizard (Zoho "Drafts")

    ALL = [DRAFT, SCHEDULED, RECEIVED, OUT_FOR_SIGNATURE, AWAITING, PROCESSING, SIGNED, DEPOSITED, DEPOSIT_FAILED,
           DECLINED, EXPIRED, CANCELLED, FAILED]
    SUCCESSFUL = [SIGNED, DEPOSITED, DEPOSIT_FAILED]  # a signature exists
    OPEN = [SCHEDULED, RECEIVED, OUT_FOR_SIGNATURE, AWAITING, PROCESSING]


class Role:
    SUPERADMIN = "superadmin"  # platform owner: every organisation
    ORG_ADMIN = "org_admin"    # manages one organisation
    SENDER = "sender"          # sends documents for signature
    ANALYST = "analyst"        # statistics and documents (read)
    AUDITOR = "auditor"        # documents and audit log (read)

    ORG_ROLES = [ORG_ADMIN, SENDER, ANALYST, AUDITOR]
    LABELS = {SUPERADMIN: "Super admin", ORG_ADMIN: "Organisation admin", SENDER: "Sender",
              ANALYST: "Analyst", AUDITOR: "Auditor"}


class OrgStatus:
    PENDING = "pending"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    REJECTED = "rejected"


CHANNELS = ["web", "mobile", "agency", "partner", "other"]


class Client(db.Model):
    """An organisation (tenant). It owns users, documents, templates and API credentials."""

    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(50), unique=True)
    client_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    secret_hash: Mapped[str] = mapped_column(String(128))
    webhook_secret: Mapped[str | None] = mapped_column(EncryptedString())
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default=OrgStatus.ACTIVE, index=True)
    contact_name: Mapped[str | None] = mapped_column(String(200))
    contact_email: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    country: Mapped[str | None] = mapped_column(String(80))
    sector: Mapped[str | None] = mapped_column(String(80))
    brand_color: Mapped[str | None] = mapped_column(String(9), default="#1d4ed8")
    self_registered: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signature_quota: Mapped[int | None] = mapped_column(Integer)  # None = unlimited
    signatures_used: Mapped[int] = mapped_column(Integer, default=0)
    # Branding
    logo_key: Mapped[str | None] = mapped_column(String(255))
    email_sender_name: Mapped[str | None] = mapped_column(String(120))
    reply_to: Mapped[str | None] = mapped_column(String(255))
    email_footer: Mapped[str | None] = mapped_column(Text)
    # Signer experience: {"modes": [...], "allow_decline": bool, "allow_delegate": bool, "lock_name": bool}
    signing_options: Mapped[dict | None] = mapped_column(JSON)
    require_2fa: Mapped[bool] = mapped_column(Boolean, default=False)
    # {"sender_on_view": bool, "sender_on_sign": bool, "completed_copy": bool, "attach_pdf": bool}
    notification_options: Mapped[dict | None] = mapped_column(JSON)
    # Data protection: delete finished documents this many days after completion (None = keep).
    retention_days: Mapped[int | None] = mapped_column(Integer)
    # The platform owner's own organisation (CATICS): listed first, chosen by default for the
    # super admin, and cannot be suspended, rejected or removed.
    is_main: Mapped[bool] = mapped_column(Boolean, default=False)
    stamp_key: Mapped[str | None] = mapped_column(String(255))  # company stamp (services.stamps)
    privacy_contact: Mapped[str | None] = mapped_column(String(255))  # shown to people asking about their data
    language: Mapped[str | None] = mapped_column(String(5))  # default language of its recipients and e-mails
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    deposit_targets: Mapped[list[DepositTarget]] = relationship(back_populates="client")

    SIGNATURE_MODES = ["typed", "drawn", "uploaded"]

    @property
    def notifications(self) -> dict:
        o = dict(self.notification_options or {})
        return {"sender_on_view": o.get("sender_on_view", False), "sender_on_sign": o.get("sender_on_sign", True),
                "completed_copy": o.get("completed_copy", True), "attach_pdf": o.get("attach_pdf", False)}

    @property
    def signer_options(self) -> dict:
        o = dict(self.signing_options or {})
        modes = [m for m in (o.get("modes") or self.SIGNATURE_MODES) if m in self.SIGNATURE_MODES]
        return {"modes": modes or ["typed"], "allow_decline": o.get("allow_decline", True),
                "allow_delegate": o.get("allow_delegate", True), "lock_name": o.get("lock_name", False)}

    @property
    def is_operational(self) -> bool:
        return self.active and self.status == OrgStatus.ACTIVE

    @property
    def quota_remaining(self) -> int | None:
        return None if self.signature_quota is None else max(self.signature_quota - self.signatures_used, 0)


class User(UserMixin, db.Model):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default=Role.ANALYST)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)  # None = platform
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Two-factor authentication (TOTP, RFC 6238)
    totp_secret: Mapped[str | None] = mapped_column(EncryptedString())
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    language: Mapped[str | None] = mapped_column(String(5))  # en | fr – interface language
    recovery_codes: Mapped[list | None] = mapped_column(JSON)  # hashes of unused one-time codes
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Invitations: the person chooses their own password from an e-mailed link
    invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invited_by: Mapped[str | None] = mapped_column(String(255))
    invite_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Stamp access: the organisation's stamp is added when this person signs (services.stamps)
    job_title: Mapped[str | None] = mapped_column(String(120))
    can_stamp: Mapped[bool] = mapped_column(Boolean, default=False)

    client: Mapped[Client | None] = relationship()

    @property
    def invite_pending(self) -> bool:
        return self.invited_at is not None and self.invite_accepted_at is None

    ROLES = Role.ORG_ROLES

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    @property
    def is_active(self) -> bool:  # Flask-Login
        return self.active

    @property
    def is_superadmin(self) -> bool:
        return self.role == Role.SUPERADMIN

    @property
    def is_admin(self) -> bool:
        """Can administer: the platform (super admin) or their own organisation."""
        return self.role in (Role.SUPERADMIN, Role.ORG_ADMIN)

    @property
    def can_send(self) -> bool:
        return self.role in (Role.SUPERADMIN, Role.ORG_ADMIN, Role.SENDER)

    @property
    def role_label(self) -> str:
        return Role.LABELS.get(self.role, self.role)


class Signatory(db.Model):
    __tablename__ = "signatories"
    __table_args__ = (UniqueConstraint("client_id", "external_id", name="uq_signatory_client_ext"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(100))  # the API's signatoryId
    full_name: Mapped[str] = mapped_column(String(200))
    id_number: Mapped[str | None] = mapped_column(EncryptedString())
    phone: Mapped[str | None] = mapped_column(EncryptedString())
    email: Mapped[str | None] = mapped_column(EncryptedString())
    segment: Mapped[str | None] = mapped_column(String(50), index=True)  # e.g. OBA
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[Client] = relationship()


class Template(db.Model):
    """A PDF with fillable form fields used to generate documents (FR-SIG-09)."""

    __tablename__ = "templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"))  # None = shared
    code: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(Integer, default=1)
    description: Mapped[str | None] = mapped_column(Text)
    fields: Mapped[list] = mapped_column(JSON, default=list)
    defaults: Mapped[dict] = mapped_column(JSON, default=dict)  # default appearance / qr / initials
    # Zoho-style roles: [{"key": "r1", "name": "Employee", "role": "signer", "order": 1}]
    roles: Mapped[list | None] = mapped_column(JSON)
    routing: Mapped[str | None] = mapped_column(String(20))  # sequential | parallel
    message: Mapped[str | None] = mapped_column(Text)
    storage_key: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    page_count: Mapped[int] = mapped_column(Integer, default=1)
    category: Mapped[str | None] = mapped_column(String(40))  # HR, Legal, Banking… (library templates)
    language: Mapped[str | None] = mapped_column(String(5))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[Client | None] = relationship()


class Certificate(db.Model):
    __tablename__ = "certificates"
    id: Mapped[int] = mapped_column(primary_key=True)
    serial_number: Mapped[str] = mapped_column(String(80), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(500))
    issuer: Mapped[str] = mapped_column(String(500))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | revoked | retired
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    volume_total: Mapped[int] = mapped_column(Integer, default=0)
    volume_used: Mapped[int] = mapped_column(Integer, default=0)
    documents_signed: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def volume_remaining(self) -> int:
        return max(self.volume_total - self.volume_used, 0)

    @property
    def validity_status(self) -> str:
        if self.status == "revoked":
            return "revoked"
        now = utcnow()
        vf, vt = _aware(self.valid_from), _aware(self.valid_to)
        if now < vf:
            return "not_yet_valid"
        if now > vt:
            return "expired"
        return "valid"

    @property
    def days_to_expiry(self) -> int:
        return (_aware(self.valid_to) - utcnow()).days


class DepositTarget(db.Model):
    """Remote destination for signed documents (FR-DEP-01..04)."""

    __tablename__ = "deposit_targets"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20))  # ftp | ftps | sftp | directory
    host: Mapped[str | None] = mapped_column(String(255))
    port: Mapped[int | None] = mapped_column(Integer)
    username: Mapped[str | None] = mapped_column(String(120))
    password: Mapped[str | None] = mapped_column(EncryptedString())
    private_key: Mapped[str | None] = mapped_column(EncryptedString())
    remote_path: Mapped[str] = mapped_column(String(500), default="/")
    filename_pattern: Mapped[str] = mapped_column(
        String(255), default="{external_ref}_{document_id}_{date}.pdf"
    )
    subfolder_pattern: Mapped[str | None] = mapped_column(String(255))  # e.g. {yyyy}/{mm}/{channel}
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[Client] = relationship(back_populates="deposit_targets")

    KINDS = ["sftp", "ftps", "ftp", "directory"]


class Document(db.Model):
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("client_id", "idempotency_key", name="uq_document_idempotency"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, default=new_uuid, index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    signatory_id: Mapped[int] = mapped_column(ForeignKey("signatories.id"), index=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    certificate_id: Mapped[int | None] = mapped_column(ForeignKey("certificates.id"))
    deposit_target_id: Mapped[int | None] = mapped_column(ForeignKey("deposit_targets.id"))

    external_reference: Mapped[str] = mapped_column(String(120), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    channel: Mapped[str] = mapped_column(String(20), index=True)
    status: Mapped[str] = mapped_column(String(20), default=DocumentStatus.RECEIVED, index=True)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    title: Mapped[str | None] = mapped_column(String(255))

    original_key: Mapped[str | None] = mapped_column(String(255))
    original_sha256: Mapped[str | None] = mapped_column(String(64))
    signed_key: Mapped[str | None] = mapped_column(String(255))
    signed_sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    page_count: Mapped[int | None] = mapped_column(Integer)
    verify_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    timestamped: Mapped[bool] = mapped_column(Boolean, default=False)
    # Long-term validation: level actually in the stored PDF, when the archive timestamp must be
    # renewed, and hashes of earlier versions of the signed PDF (they still verify).
    ltv_level: Mapped[str | None] = mapped_column(String(20), index=True)
    ltv_renew_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    archive_hashes: Mapped[str | None] = mapped_column(Text)

    callback_url: Mapped[str | None] = mapped_column(String(500))
    error_code: Mapped[str | None] = mapped_column(String(50))
    error_message: Mapped[str | None] = mapped_column(Text)

    # Agreement workflow (multi-recipient, Adobe Sign style)
    workflow: Mapped[str] = mapped_column(String(20), default="api")  # api | agreement
    routing: Mapped[str | None] = mapped_column(String(20))  # sequential | parallel
    sender_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    message: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_days: Mapped[int | None] = mapped_column(Integer)
    first_viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    bulk_id: Mapped[str | None] = mapped_column(String(36), index=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    sign_link_id: Mapped[int | None] = mapped_column(ForeignKey("sign_links.id"), index=True)
    drive_file_id: Mapped[str | None] = mapped_column(String(120))  # signed copy saved in Google Drive
    folder_id: Mapped[int | None] = mapped_column(ForeignKey("folders.id"), index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    deposited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # files deleted (retention / erasure)

    client: Mapped[Client] = relationship()
    signatory: Mapped[Signatory] = relationship()
    sender: Mapped[User | None] = relationship()
    recipients: Mapped[list[Recipient]] = relationship(back_populates="document", order_by="Recipient.order_index, Recipient.id")
    template: Mapped[Template | None] = relationship()
    certificate: Mapped[Certificate | None] = relationship()
    deposit_target: Mapped[DepositTarget | None] = relationship()
    sign_link: Mapped[SignLink | None] = relationship()
    folder: Mapped[Folder | None] = relationship()
    fields: Mapped[list[Field]] = relationship(
        primaryjoin="Field.document_id == Document.id", order_by="Field.page, Field.y, Field.x", viewonly=True)
    events: Mapped[list[SignatureEvent]] = relationship(back_populates="document", order_by="SignatureEvent.id")
    deposit_logs: Mapped[list[DepositLog]] = relationship(
        back_populates="document", order_by="DepositLog.id.desc()"
    )


class SignatureEvent(db.Model):
    """Evidence record for one applied signature (NFR-AUD-03, FR-IDV-03)."""

    __tablename__ = "signature_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)
    signatory_id: Mapped[int] = mapped_column(ForeignKey("signatories.id"))
    certificate_serial: Mapped[str] = mapped_column(String(80))
    original_sha256: Mapped[str] = mapped_column(String(64))
    signed_sha256: Mapped[str] = mapped_column(String(64))
    signature_level: Mapped[str] = mapped_column(String(20))  # PAdES-B-B | PAdES-B-T
    timestamp_info: Mapped[dict | None] = mapped_column(JSON)
    consent: Mapped[dict] = mapped_column(JSON, default=dict)
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document] = relationship(back_populates="events")


class DepositLog(db.Model):
    __tablename__ = "deposit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)
    target_id: Mapped[int | None] = mapped_column(ForeignKey("deposit_targets.id"))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20))  # success | failed
    remote_file: Mapped[str | None] = mapped_column(String(700))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document] = relationship(back_populates="deposit_logs")
    target: Mapped[DepositTarget | None] = relationship()


class Alert(db.Model):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)  # None = platform
    kind: Mapped[str] = mapped_column(String(40), index=True)  # cert_quota | cert_expiry | deposit_failed
    severity: Mapped[str] = mapped_column(String(20), default="warning")
    message: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(String(120), unique=True)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified_to: Mapped[str | None] = mapped_column(Text)


class ErrorEvent(db.Model):
    """Unexpected application errors, grouped by where they happen (monitoring)."""

    __tablename__ = "error_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    exc_type: Mapped[str] = mapped_column(String(120))
    message: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(300))
    path: Mapped[str | None] = mapped_column(String(300))
    traceback: Mapped[str | None] = mapped_column(Text)
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(db.Model):
    """Tamper-evident, hash-chained audit trail (NFR-AUD-01/02)."""

    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    client_id: Mapped[int | None] = mapped_column(Integer, index=True)  # organisation concerned
    actor_type: Mapped[str] = mapped_column(String(20))  # user | client | system | public
    actor_id: Mapped[str | None] = mapped_column(String(64))
    actor_label: Mapped[str | None] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(80), index=True)
    object_type: Mapped[str | None] = mapped_column(String(40))
    object_id: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(20), default="success")
    ip: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Recipient(db.Model):
    """A person in an agreement's routing: signer, approver or copy (CC)."""

    __tablename__ = "recipients"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)
    order_index: Mapped[int] = mapped_column(Integer, default=1)
    role: Mapped[str] = mapped_column(String(20), default="signer")  # signer | approver | cc
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(EncryptedString())
    status: Mapped[str] = mapped_column(String(20), default="waiting")
    # waiting | sent | viewed | signed | approved | declined | delegated | cancelled | expired | copied
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    auth_method: Mapped[str] = mapped_column(String(20), default="none")  # none | email_otp | access_code
    access_code_hash: Mapped[str | None] = mapped_column(String(128))
    otp: Mapped[dict | None] = mapped_column(JSON)
    auth_guard: Mapped[dict | None] = mapped_column(JSON)  # code sends and failures (services.auth_guard)
    placement: Mapped[dict | None] = mapped_column(JSON)  # {page, x, y, width, height}
    signature_type: Mapped[str | None] = mapped_column(String(10))  # typed | drawn | uploaded
    signature_text: Mapped[str | None] = mapped_column(String(200))
    signature_key: Mapped[str | None] = mapped_column(String(255))  # stored image
    stamp_key: Mapped[str | None] = mapped_column(String(255))  # official stamp captured when they signed
    signer_title: Mapped[str | None] = mapped_column(String(120))  # e.g. "President", from their user account
    decline_reason: Mapped[str | None] = mapped_column(Text)
    delegated_to_id: Mapped[int | None] = mapped_column(ForeignKey("recipients.id"))
    role_key: Mapped[str | None] = mapped_column(String(40))  # template role this recipient fills
    language: Mapped[str | None] = mapped_column(String(5))  # signing page and e-mail language
    notify_channel: Mapped[str | None] = mapped_column(String(10))  # email | sms | whatsapp (in addition to e-mail)
    role_name: Mapped[str | None] = mapped_column(String(120))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reminder_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminders_sent: Mapped[int] = mapped_column(Integer, default=0)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document] = relationship(back_populates="recipients")

    ROLES = ["signer", "approver", "cc"]
    DONE = ["signed", "approved", "delegated", "copied"]

    @property
    def is_done(self) -> bool:
        return self.status in self.DONE


class EmailMessage(db.Model):
    """Outbox: every e-mail the platform sends (delivered by SMTP when configured)."""

    __tablename__ = "email_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), index=True)
    to_email: Mapped[str] = mapped_column(String(255))
    to_name: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(300))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(40))
    from_name: Mapped[str | None] = mapped_column(String(200))
    reply_to: Mapped[str | None] = mapped_column(String(255))
    attach_signed: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | sent | failed | logged
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int | None] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))



    @property
    def delivery_seconds(self) -> int | None:
        """Time from creation to hand-over to the mail server."""
        if not self.sent_at or not self.created_at:
            return None
        return max(int((_aware(self.sent_at) - _aware(self.created_at)).total_seconds()), 0)

class Setting(db.Model):
    """Platform settings editable by the super admin."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text)

    @staticmethod
    def get(key: str, default: str | None = None) -> str | None:
        row = db.session.get(Setting, key)
        return row.value if row else default

    @staticmethod
    def put(key: str, value: str) -> None:
        row = db.session.get(Setting, key)
        if row is None:
            db.session.add(Setting(key=key, value=value))
        else:
            row.value = value


class DriveConnection(db.Model):
    """An organisation's Google Drive link (OAuth refresh token, encrypted)."""

    __tablename__ = "drive_connections"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), unique=True)
    account_email: Mapped[str | None] = mapped_column(String(255))
    refresh_token: Mapped[str | None] = mapped_column(EncryptedString())
    access_token: Mapped[str | None] = mapped_column(EncryptedString())
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    folder_id: Mapped[str | None] = mapped_column(String(120))  # where signed copies are saved
    folder_name: Mapped[str | None] = mapped_column(String(255))
    auto_save: Mapped[bool] = mapped_column(Boolean, default=True)
    connected_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)
    files_saved: Mapped[int] = mapped_column(Integer, default=0)

    client: Mapped[Client] = relationship()
    connected_by: Mapped[User | None] = relationship()


class SignLink(db.Model):
    """A public signing form: anyone with the link (or QR code) fills in their name and signs."""

    __tablename__ = "sign_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(255))  # name of each signed document
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    pdf_key: Mapped[str | None] = mapped_column(String(255))  # uploaded PDF when no template
    page_count: Mapped[int] = mapped_column(Integer, default=1)
    message: Mapped[str | None] = mapped_column(Text)
    auth_method: Mapped[str] = mapped_column(String(20), default="email_otp")  # none | email_otp
    max_responses: Mapped[int | None] = mapped_column(Integer)
    responses: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | paused | ended
    countersigner_email: Mapped[str | None] = mapped_column(String(255))
    countersigner_name: Mapped[str | None] = mapped_column(String(200))
    save_to_drive: Mapped[bool] = mapped_column(Boolean, default=False)
    deposit: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    last_response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[Client] = relationship()
    template: Mapped[Template | None] = relationship()
    created_by: Mapped[User | None] = relationship()

    @property
    def state(self) -> str:
        """active | paused | ended | expired | full."""
        if self.status != "active":
            return self.status
        if self.expires_at and utcnow() > _aware(self.expires_at):
            return "expired"
        if self.max_responses and self.responses >= self.max_responses:
            return "full"
        return "active"


class Contact(db.Model):
    """Address book of an organisation, used to fill in recipients."""

    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("client_id", "email", name="uq_contact_client_email"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    company: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    documents_sent: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrgDocument(db.Model):
    """Supporting documents an organisation provides for its registration review (KYB)."""

    __tablename__ = "org_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # registration | id | tax | other
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(80))
    storage_key: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="submitted")  # submitted | accepted | rejected
    review_note: Mapped[str | None] = mapped_column(Text)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    KINDS = {"registration": "Business registration certificate", "id": "ID of the legal representative",
             "tax": "Tax identification", "other": "Other document"}

    @property
    def kind_label(self) -> str:
        return self.KINDS.get(self.kind, self.kind)


class ApiKey(db.Model):
    """Long-lived API key, sent as `Authorization: Bearer csk_<prefix>_<secret>`."""

    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    prefix: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    secret_hash: Mapped[str] = mapped_column(String(128))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship()

    @property
    def is_valid(self) -> bool:
        if self.revoked_at:
            return False
        return not (self.expires_at and utcnow() > _aware(self.expires_at))


class Folder(db.Model):
    """Document folders (Zoho Sign style), per organisation."""

    __tablename__ = "folders"
    __table_args__ = (UniqueConstraint("client_id", "name", name="uq_folder_client_name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Field(db.Model):
    """A field placed on a page: on a document (for a recipient) or on a template (for a role).
    Position and size are fractions of the page (0–1), measured from the top-left corner."""

    __tablename__ = "fields"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), index=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"), index=True)
    recipient_id: Mapped[int | None] = mapped_column(ForeignKey("recipients.id"), index=True)
    role_key: Mapped[str | None] = mapped_column(String(40))
    type: Mapped[str] = mapped_column(String(20))
    page: Mapped[int] = mapped_column(Integer, default=1)
    x: Mapped[float] = mapped_column(Float)
    y: Mapped[float] = mapped_column(Float)
    w: Mapped[float] = mapped_column(Float)
    h: Mapped[float] = mapped_column(Float)
    required: Mapped[bool] = mapped_column(Boolean, default=True)
    label: Mapped[str | None] = mapped_column(String(120))
    value: Mapped[str | None] = mapped_column(Text)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    recipient: Mapped[Recipient | None] = relationship()

    TYPES = {"signature": "Signature", "initials": "Initials", "date": "Date signed", "name": "Full name",
             "email": "E-mail", "company": "Company", "title": "Job title", "text": "Text box",
             "checkbox": "Checkbox"}
    AUTO = ("date", "name", "email")  # filled automatically when the recipient signs
    DEFAULT_SIZE = {"signature": (0.25, 0.06), "initials": (0.09, 0.05), "date": (0.17, 0.03),
                    "name": (0.25, 0.03), "email": (0.28, 0.03), "company": (0.25, 0.03),
                    "title": (0.22, 0.03), "text": (0.25, 0.03), "checkbox": (0.025, 0.018)}

    def as_dict(self) -> dict:
        return {"id": self.id, "type": self.type, "page": self.page, "x": self.x, "y": self.y, "w": self.w,
                "h": self.h, "required": self.required, "label": self.label or "",
                "recipient": self.recipient_id, "role": self.role_key, "value": self.value}


class MailConfig(db.Model):
    """Outgoing e-mail server. client_id NULL = the platform server; an organisation can use its own."""

    __tablename__ = "mail_configs"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=587)
    security: Mapped[str] = mapped_column(String(10), default="starttls")  # starttls | ssl | none
    username: Mapped[str | None] = mapped_column(String(255))
    password: Mapped[str | None] = mapped_column(EncryptedString())
    from_email: Mapped[str] = mapped_column(String(255))
    from_name: Mapped[str | None] = mapped_column(String(120))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_error: Mapped[str | None] = mapped_column(Text)

    PRESETS = {
        "gmail": ("smtp.gmail.com", 587, "starttls"),
        "outlook": ("smtp.office365.com", 587, "starttls"),
        "zoho": ("smtp.zoho.com", 465, "ssl"),
        "sendgrid": ("smtp.sendgrid.net", 587, "starttls"),
        "mailgun": ("smtp.mailgun.org", 587, "starttls"),
        "ses": ("email-smtp.eu-west-1.amazonaws.com", 587, "starttls"),
    }


class SmsConfig(db.Model):
    """SMS / WhatsApp provider of the platform (one row)."""

    __tablename__ = "sms_configs"
    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    provider: Mapped[str] = mapped_column(String(20), default="log")  # log | twilio | africastalking | http
    account: Mapped[str | None] = mapped_column(String(255))  # Twilio Account SID / Africa's Talking username
    secret: Mapped[str | None] = mapped_column(EncryptedString())  # Twilio auth token / AT API key
    sender: Mapped[str | None] = mapped_column(String(40))  # SMS sender ID or number
    whatsapp_from: Mapped[str | None] = mapped_column(String(40))  # WhatsApp-enabled number (Twilio)
    sandbox: Mapped[bool] = mapped_column(Boolean, default=False)  # Africa's Talking sandbox
    http_url: Mapped[str | None] = mapped_column(String(500))
    http_headers: Mapped[str | None] = mapped_column(EncryptedString())  # JSON object
    http_body: Mapped[str | None] = mapped_column(Text)  # JSON template with {to} {message} {sender}
    default_country: Mapped[str] = mapped_column(String(6), default="+228")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_error: Mapped[str | None] = mapped_column(Text)

    PROVIDERS = {"log": "Test mode (messages are only listed in the outbox)", "twilio": "Twilio (SMS and WhatsApp)",
                 "africastalking": "Africa's Talking (SMS)", "http": "Other SMS gateway (HTTP API)"}


class SmsMessage(db.Model):
    __tablename__ = "sms_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"), index=True)
    to_phone: Mapped[str] = mapped_column(String(40))
    channel: Mapped[str] = mapped_column(String(10), default="sms")  # sms | whatsapp
    kind: Mapped[str] = mapped_column(String(40))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | sent | failed | logged
    provider_id: Mapped[str | None] = mapped_column(String(120))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int | None] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebhookEndpoint(db.Model):
    """An organisation's URL that receives signed event notifications."""

    __tablename__ = "webhook_endpoints"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    url: Mapped[str] = mapped_column(String(1000))
    description: Mapped[str | None] = mapped_column(String(200))
    events: Mapped[list] = mapped_column(JSON, default=list)  # empty = all events
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[int | None] = mapped_column(Integer)
    failures: Mapped[int] = mapped_column(Integer, default=0)

    EVENTS = {
        "agreement.sent": "Document sent to recipients",
        "recipient.viewed": "A recipient opened the document",
        "recipient.signed": "A recipient signed or approved",
        "document.signed": "Document completed and sealed",
        "agreement.declined": "A recipient declined",
        "agreement.cancelled": "Document recalled",
        "agreement.expired": "Document expired",
        "document.deposited": "Signed copy archived",
        "document.deposit_failed": "Archiving failed",
        "document.failed": "Signing failed",
    }

    def wants(self, event: str) -> bool:
        return self.active and (not self.events or event in self.events or event == "ping")


class WebhookDelivery(db.Model):
    __tablename__ = "webhook_deliveries"
    id: Mapped[int] = mapped_column(primary_key=True)
    endpoint_id: Mapped[int | None] = mapped_column(ForeignKey("webhook_endpoints.id"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    url: Mapped[str] = mapped_column(String(1000))
    event: Mapped[str] = mapped_column(String(60))
    document_public_id: Mapped[str | None] = mapped_column(String(36))
    status_code: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    request_body: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class DataRequest(db.Model):
    """A person's request to export or erase their personal data (one per organisation)."""

    __tablename__ = "data_requests"
    STATUSES = ("open", "on_hold", "completed", "rejected", "cancelled")
    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[str] = mapped_column(String(20), default="erasure")  # erasure | export
    subject_type: Mapped[str] = mapped_column(String(20), default="recipient")  # recipient | user
    email: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    reason: Mapped[str | None] = mapped_column(Text)  # from the person
    admin_note: Mapped[str | None] = mapped_column(Text)  # hold / rejection reason, shown to the person
    delete_documents: Mapped[bool] = mapped_column(Boolean, default=False)
    language: Mapped[str | None] = mapped_column(String(5))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    handled_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    client: Mapped[Client | None] = relationship()
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    handled_by: Mapped[User | None] = relationship(foreign_keys=[handled_by_id])


class BulkSend(db.Model):
    """One document sent to many people from a spreadsheet; each row gets its own copy."""

    __tablename__ = "bulk_sends"
    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), unique=True, default=lambda: str(uuid.uuid4()))
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    sender_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(255))
    title_pattern: Mapped[str] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(20))  # upload | template
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    pdf_key: Mapped[str | None] = mapped_column(String(255))
    file_name: Mapped[str | None] = mapped_column(String(255))
    columns: Mapped[list | None] = mapped_column(JSON)
    mapping: Mapped[dict | None] = mapped_column(JSON)  # slot -> column, e.g. {"signer.email": "E-mail"}
    fixed: Mapped[dict | None] = mapped_column(JSON)  # roles filled the same for every row
    options: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="preview", index=True)  # preview|sending|done|cancelled
    total: Mapped[int] = mapped_column(Integer, default=0)
    sent: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    progress_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    client: Mapped[Client] = relationship()
    sender: Mapped[User | None] = relationship()
    template: Mapped[Template | None] = relationship()


class BulkRow(db.Model):
    __tablename__ = "bulk_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    bulk_id: Mapped[int] = mapped_column(ForeignKey("bulk_sends.id"), index=True)
    row_number: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(JSON)
    name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending|invalid|sent|failed|skipped
    error: Mapped[str | None] = mapped_column(Text)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id"))

    document: Mapped[Document | None] = relationship()


class RateCounter(db.Model):
    """Request counters for rate limiting, shared by all web workers (one row per key and minute)."""

    __tablename__ = "rate_counters"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window: Mapped[int] = mapped_column(Integer, primary_key=True)  # minutes since epoch
    count: Mapped[int] = mapped_column(Integer, default=0)

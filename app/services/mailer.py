"""Outgoing e-mail. Every message is stored in the outbox; it is delivered by SMTP when
SMTP_HOST is set, otherwise it stays visible in the console's E-mail outbox."""
from __future__ import annotations

import smtplib
import ssl
import threading
import time
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr, formatdate, make_msgid

from flask import current_app, render_template

from ..extensions import db
from ..models import Client, EmailMessage, utcnow
from . import jobs


def _platform_lang() -> str:
    from ..models import Setting

    return Setting.get("default_language") or "en"


def language_for(email: str, client: Client | None = None, recipient=None) -> str:
    """Language for an e-mail: the recipient's, the user's, else the organisation's / platform's."""
    from ..models import User

    if recipient is not None and recipient.language:
        return recipient.language
    user = db.session.query(User).filter_by(email=(email or "").lower()).first()
    if user is not None and user.language:
        return user.language
    return (client.language if client else None) or _platform_lang()


def server_for(client_id: int | None) -> dict | None:
    """Mail server to use: the organisation's own, else the platform's (console settings), else .env."""
    from ..models import MailConfig

    rows = []
    if client_id:
        rows.append(db.session.query(MailConfig).filter_by(client_id=client_id, enabled=True).one_or_none())
    rows.append(db.session.query(MailConfig).filter(MailConfig.client_id.is_(None), MailConfig.enabled.is_(True)).first())
    for row in rows:
        if row is not None and row.host:
            return {"host": row.host, "port": row.port, "security": row.security, "user": row.username or "",
                    "password": row.password or "", "from_email": row.from_email, "from_name": row.from_name,
                    "source": "organisation" if row.client_id else "platform"}
    cfg = current_app.config
    if cfg.get("SMTP_HOST"):
        return {"host": cfg["SMTP_HOST"], "port": cfg["SMTP_PORT"],
                "security": "ssl" if cfg["SMTP_SSL"] else ("starttls" if cfg["SMTP_STARTTLS"] else "none"),
                "user": cfg["SMTP_USER"], "password": cfg["SMTP_PASSWORD"], "from_email": cfg["MAIL_FROM"],
                "from_name": cfg["MAIL_FROM_NAME"], "source": "env"}
    return None


_local = threading.local()
KEEP_OPEN_SECONDS = 50  # most servers drop idle connections after about a minute


def _connect(server_cfg: dict):
    ctx = ssl.create_default_context()
    if server_cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(server_cfg["host"], int(server_cfg["port"]), context=ctx, timeout=20)
    else:
        server = smtplib.SMTP(server_cfg["host"], int(server_cfg["port"]), timeout=20)
        if server_cfg["security"] == "starttls":
            server.starttls(context=ctx)
    if server_cfg.get("user"):
        server.login(server_cfg["user"], server_cfg.get("password") or "")
    return server


def _close(server) -> None:
    try:
        server.quit()
    except Exception:  # noqa: BLE001
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass


def _smtp_send(server_cfg: dict, mime, reuse: bool = True) -> None:
    """Send one message. Each message thread keeps its SMTP connection open for a short while,
    so a burst of e-mails (bulk send, reminders) skips the connect / TLS / login round-trips."""
    if not reuse:
        server = _connect(server_cfg)
        try:
            server.send_message(mime)
        finally:
            _close(server)
        return
    key = (server_cfg["host"], int(server_cfg["port"]), server_cfg["security"], server_cfg.get("user") or "",
           server_cfg.get("password") or "")
    cached = getattr(_local, "conn", None)
    if cached and (cached[0] != key or time.monotonic() - cached[2] > KEEP_OPEN_SECONDS):
        _close(cached[1])
        cached = _local.conn = None
    for attempt in (1, 2):
        if cached is None:
            cached = (key, _connect(server_cfg), time.monotonic())
            _local.conn = cached
        try:
            cached[1].send_message(mime)
            _local.conn = (key, cached[1], time.monotonic())
            return
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException):
            raise  # the server answered (e.g. unknown address): the connection itself is fine
        except (smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError, OSError):
            # the kept connection went stale: reconnect once
            _close(cached[1])
            cached = _local.conn = None
            if attempt == 2:
                raise


def test_send(server_cfg: dict, to_email: str) -> tuple[bool, str | None]:
    """Send a short test message with these settings. Returns (ok, error)."""
    mime = MimeMessage()
    mime["Subject"] = "CATICS-SIGN test e-mail"
    mime["From"] = formataddr((server_cfg.get("from_name") or "CATICS-SIGN", server_cfg["from_email"]))
    mime["To"] = to_email
    mime.set_content("This is a test message from CATICS-SIGN. Your e-mail settings work.")
    try:
        _smtp_send(server_cfg, mime, reuse=False)
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:500]


def send(*, to_email: str, to_name: str | None, subject: str, template: str, kind: str,
         client: Client | None = None, document_id: int | None = None, attach_signed: bool = False,
         lang: str | None = None, **ctx) -> EmailMessage:
    brand = (client.brand_color if client and client.brand_color else "#1d4ed8")
    org_name = client.name if client else "CATICS-SIGN"
    base = current_app.config["PUBLIC_BASE_URL"]
    logo_url = f"{base}/brand/{client.id}/logo.png" if client and client.logo_key else None
    if logo_url is None:
        from ..models import Setting

        if Setting.get("platform_logo_key"):
            logo_url = f"{base}/brand/platform/logo.png"
    footer = (client.email_footer or "").strip() if client else ""
    from_name = None
    if client:
        from_name = (client.email_sender_name or "").strip() or f"{client.name} via CATICS-SIGN"
    html = render_template(f"email/{template}.html", brand=brand, org_name=org_name, to_name=to_name,
                           logo_url=logo_url, footer=footer, **ctx)
    text = render_template(f"email/{template}.txt", org_name=org_name, to_name=to_name, **ctx)
    if footer:
        text = f"{text.rstrip()}\n\n--\n{footer}\n"
    from .. import i18n

    lang = lang if lang in i18n.LANGUAGES else ((client.language if client else None) or _platform_lang())
    if lang != "en":
        html = i18n.translate_html(html, lang)
        text = i18n.translate_text_email(text, lang)
        subject = i18n.translate(subject, lang)
    msg = EmailMessage(client_id=client.id if client else None, document_id=document_id, to_email=to_email,
                       to_name=to_name, subject=subject, body_text=text, body_html=html, kind=kind,
                       from_name=from_name[:200] if from_name else None,
                       reply_to=(client.reply_to or None) if client else None,
                       attach_signed=bool(attach_signed),
                       status="queued" if server_for(client.id if client else None)
                       and not current_app.config.get("MESSAGES_SUPPRESSED") else "logged")
    db.session.add(msg)
    db.session.flush()
    if msg.status == "queued":
        mid = msg.id
        db.session.commit()
        jobs.submit_message(deliver, mid)
    return msg


def deliver(message_id: int, quick: bool = True) -> bool:
    """Send one queued message. quick=False (worker retries) skips the immediate retries."""
    from datetime import timedelta

    from sqlalchemy import func, update

    # Claim the message so the worker's retry and this thread never send it twice.
    stale = utcnow() - timedelta(minutes=5)
    claimed = db.session.execute(
        update(EmailMessage).where(
            EmailMessage.id == message_id,
            (EmailMessage.status.in_(["queued", "failed"]))
            | ((EmailMessage.status == "sending")
               & ((EmailMessage.last_attempt_at.is_(None)) | (EmailMessage.last_attempt_at < stale))))
        .values(status="sending", attempts=func.coalesce(EmailMessage.attempts, 0) + 1, last_attempt_at=utcnow()))
    db.session.commit()
    if claimed.rowcount == 0:
        return False
    msg = db.session.get(EmailMessage, message_id)
    db.session.refresh(msg)
    server_cfg = server_for(msg.client_id)
    if server_cfg is None:
        msg.status = "logged"
        db.session.commit()
        return False
    mime = MimeMessage()
    mime["Subject"] = msg.subject
    mime["From"] = formataddr((msg.from_name or server_cfg.get("from_name") or "CATICS-SIGN", server_cfg["from_email"]))
    mime["To"] = formataddr((msg.to_name or "", msg.to_email))
    # Date and Message-ID: without them many providers score the message as spam or hold it.
    mime["Date"] = formatdate(localtime=False)
    domain = (server_cfg["from_email"].split("@", 1) + ["catics-sign.local"])[1]
    mime["Message-ID"] = make_msgid(idstring=f"catics{msg.id}", domain=domain)
    if msg.reply_to:
        mime["Reply-To"] = msg.reply_to
    mime.set_content(msg.body_text)
    mime.add_alternative(msg.body_html, subtype="html")
    if msg.attach_signed and msg.document_id:
        from .. import storage
        from ..models import Document

        doc = db.session.get(Document, msg.document_id)
        if doc is not None and doc.signed_key:
            safe = "".join(ch for ch in (doc.title or "document") if ch.isalnum() or ch in " -_")[:80].strip()
            mime.add_attachment(storage.load(doc.signed_key), maintype="application", subtype="pdf",
                                filename=f"{safe or 'document'} (signed).pdf")
    exc = None
    from . import delivery

    waits = [0] + ([] if current_app.config.get("TESTING") or not quick else delivery.quick_waits())
    for wait in waits:
        if wait:
            time.sleep(wait)  # transient problem (network, server busy): retry within seconds
        try:
            _smtp_send(server_cfg, mime)
            msg.status, msg.sent_at, msg.error = "sent", utcnow(), None
            db.session.commit()
            return True
        except Exception as e:  # noqa: BLE001
            exc = e
            if _is_permanent(e) or isinstance(e, smtplib.SMTPAuthenticationError):
                break
    if exc is not None:
        permanent = _is_permanent(exc)
        msg.status, msg.error = ("bounced" if permanent else "failed"), f"{type(exc).__name__}: {exc}"[:1000]
        db.session.commit()
        current_app.logger.warning("e-mail %s to %s failed: %s", msg.id, msg.to_email, exc)
        if permanent:
            _report_bounce(msg)
        return False


def _is_permanent(exc: Exception) -> bool:
    """The server refused the address for good (5xx): retrying will not help."""
    import smtplib

    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [c for c, _ in exc.recipients.values()]
        return bool(codes) and all(500 <= c < 600 for c in codes)
    if isinstance(exc, smtplib.SMTPResponseException) and not isinstance(exc, smtplib.SMTPAuthenticationError):
        # 530/535: our own login is wrong – a configuration problem, not a bad address.
        return 500 <= exc.smtp_code < 600 and exc.smtp_code not in (530, 535)
    return False


def _report_bounce(msg: EmailMessage) -> None:
    """Tell the sender of the document that a recipient's address does not work."""
    from ..models import Document, User
    from . import alerts

    if msg.kind == "alert":
        return
    doc = db.session.get(Document, msg.document_id) if msg.document_id else None
    alerts.raise_alert(f"email_bounced:{msg.id}", "warning",
                       f"E-mail to {msg.to_email} was rejected" + (f" (document “{doc.title}”)" if doc else "")
                       + f": {(msg.error or '')[:200]}", kind="email_bounced",
                       client_id=msg.client_id, notify=False)
    sender = db.session.get(User, doc.sender_user_id) if doc is not None and doc.sender_user_id else None
    if sender is not None and sender.email != msg.to_email:
        base = current_app.config["PUBLIC_BASE_URL"]
        send(to_email=sender.email, to_name=sender.name, subject=f"E-mail not delivered: {doc.title}",
             template="notice", kind="bounce", client=doc.client, document_id=doc.id, lang=sender.language,
             heading="An e-mail could not be delivered",
             paragraphs=[f"The message to {msg.to_email} about “{doc.title}” was rejected by their mail server.",
                         "Check the address, then correct the recipient or send the link another way."],
             url=f"{base}/documents/{doc.public_id}", button="Open the document")

"""SMS and WhatsApp messages: signing invitations, reminders, identity codes, completion notices.

Providers (Settings › Platform › SMS & WhatsApp):
- log            – test mode: messages are only listed in the outbox
- twilio         – SMS and WhatsApp (https://www.twilio.com)
- africastalking – SMS across Africa (https://africastalking.com)
- http           – any SMS gateway with an HTTP API (local operators, aggregators): a URL, headers and a JSON
                   body template with {to}, {message} and {sender}

WhatsApp note: messages a business starts must use a template approved by Meta. Configure the
approved template text in your Twilio account; recipients who already wrote to your number can
receive free-form messages for 24 hours.
"""
from __future__ import annotations

import json
import re

import requests
from flask import current_app

from .. import audit
from ..extensions import db
from ..models import Client, SmsConfig, SmsMessage, utcnow
from . import jobs

TIMEOUT = 15

TEXTS = {
    "en": {
        "sign_request": "{org}: {sender} asks you to {action} \"{title}\". Open: {url}",
        "reminder": "Reminder from {org}: \"{title}\" is waiting for you to {action}. Open: {url}",
        "otp": "Your code to open \"{title}\": {code}. Valid {minutes} min. Never share it.",
        "completed": "{org}: \"{title}\" is signed by everyone. Download: {url}",
        "test": "CATICS-SIGN test message. Your SMS settings work.",
        "sign": "sign", "approve": "approve",
    },
    "fr": {
        "sign_request": "{org} : {sender} vous demande de {action} « {title} ». Ouvrir : {url}",
        "reminder": "Relance de {org} : « {title} » attend que vous le {action_past}. Ouvrir : {url}",
        "otp": "Votre code pour ouvrir « {title} » : {code}. Valable {minutes} min. Ne le communiquez jamais.",
        "completed": "{org} : « {title} » est signé par tous. Télécharger : {url}",
        "test": "Message de test CATICS-SIGN. Vos paramètres SMS fonctionnent.",
        "sign": "signer", "approve": "approuver", "sign_past": "signiez", "approve_past": "approuviez",
    },
}


def text(kind: str, lang: str, **values) -> str:
    t = TEXTS.get(lang) or TEXTS["en"]
    action = values.pop("action", "sign")
    values["action"] = t.get(action, action)
    values["action_past"] = t.get(f"{action}_past", values["action"])
    return t[kind].format(**values)


def config() -> SmsConfig | None:
    cfg = db.session.query(SmsConfig).first()
    return cfg if cfg is not None and cfg.enabled else None


def available() -> bool:
    return config() is not None


def whatsapp_available() -> bool:
    cfg = config()
    return bool(cfg and (cfg.provider == "log" or (cfg.provider == "twilio" and cfg.whatsapp_from)))


def normalize(phone: str | None, default_country: str = "+228") -> str | None:
    """E.164 form (+22890123456). Local numbers get the default country code."""
    raw = re.sub(r"[^\d+]", "", phone or "")
    if not raw:
        return None
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    if not raw.startswith("+"):
        cc = (default_country or "+228").lstrip("+")
        # Spreadsheets drop the "+": 22890123456 is already international (country code + 8 digits).
        if raw.startswith(cc) and len(raw) - len(cc) >= 8 and not raw.startswith("0"):
            raw = "+" + raw
        else:
            raw = "+" + cc + raw.lstrip("0")
    return raw if re.fullmatch(r"\+\d{8,15}", raw) else None


def send(*, to: str, body: str, kind: str, channel: str = "sms", client: Client | None = None,
         document_id: int | None = None) -> SmsMessage | None:
    cfg = config()
    phone = normalize(to, cfg.default_country if cfg else "+228")
    if phone is None:
        return None
    if channel == "whatsapp" and not whatsapp_available():
        channel = "sms"
    msg = SmsMessage(client_id=client.id if client else None, document_id=document_id, to_phone=phone,
                     channel=channel, kind=kind, body=body[:1000],
                     status="queued" if cfg and cfg.provider != "log"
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
    import time
    from datetime import timedelta

    from flask import current_app
    from sqlalchemy import func, update

    from . import delivery

    cfg = config()
    if cfg is None or cfg.provider == "log":
        msg = db.session.get(SmsMessage, message_id)
        if msg is not None and msg.status in ("queued", "failed"):
            msg.status = "logged"
            db.session.commit()
        return False
    stale = utcnow() - timedelta(minutes=5)
    claimed = db.session.execute(
        update(SmsMessage).where(
            SmsMessage.id == message_id,
            (SmsMessage.status.in_(["queued", "failed"]))
            | ((SmsMessage.status == "sending")
               & ((SmsMessage.last_attempt_at.is_(None)) | (SmsMessage.last_attempt_at < stale))))
        .values(status="sending", attempts=func.coalesce(SmsMessage.attempts, 0) + 1, last_attempt_at=utcnow()))
    db.session.commit()
    if claimed.rowcount == 0:
        return False
    msg = db.session.get(SmsMessage, message_id)
    db.session.refresh(msg)
    waits = [0] + ([] if current_app.config.get("TESTING") or not quick else delivery.quick_waits())
    exc = None
    for wait in waits:
        if wait:
            time.sleep(wait)
        try:
            msg.provider_id = _dispatch(cfg, msg.to_phone, msg.body, msg.channel)
            msg.status, msg.sent_at, msg.error = "sent", utcnow(), None
            db.session.commit()
            return True
        except Exception as e:  # noqa: BLE001
            exc = e
    msg.status, msg.error = "failed", f"{type(exc).__name__}: {exc}"[:1000]
    db.session.commit()
    current_app.logger.warning("sms %s to %s failed: %s", msg.id, msg.to_phone, exc)
    return False


class SmsError(Exception):
    pass


def _dispatch(cfg: SmsConfig, to: str, body: str, channel: str) -> str | None:
    if cfg.provider == "twilio":
        if not (cfg.account and cfg.secret):
            raise SmsError("Twilio Account SID and auth token are required.")
        sender = cfg.whatsapp_from if channel == "whatsapp" else cfg.sender
        if not sender:
            raise SmsError("Set the sender number" + (" for WhatsApp." if channel == "whatsapp" else "."))
        prefix = "whatsapp:" if channel == "whatsapp" else ""
        resp = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{cfg.account}/Messages.json",
                             auth=(cfg.account, cfg.secret), timeout=TIMEOUT,
                             data={"From": f"{prefix}{sender}" if prefix and not sender.startswith(prefix) else sender,
                                   "To": f"{prefix}{to}", "Body": body})
        if resp.status_code >= 300:
            raise SmsError(f"Twilio HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json().get("sid")
    if cfg.provider == "africastalking":
        if not (cfg.account and cfg.secret):
            raise SmsError("Africa's Talking username and API key are required.")
        host = "api.sandbox.africastalking.com" if cfg.sandbox else "api.africastalking.com"
        data = {"username": cfg.account, "to": to, "message": body}
        if cfg.sender:
            data["from"] = cfg.sender
        resp = requests.post(f"https://{host}/version1/messaging", data=data, timeout=TIMEOUT,
                             headers={"apiKey": cfg.secret, "Accept": "application/json"})
        if resp.status_code >= 300:
            raise SmsError(f"Africa's Talking HTTP {resp.status_code}: {resp.text[:200]}")
        recips = (resp.json().get("SMSMessageData") or {}).get("Recipients") or []
        if recips and str(recips[0].get("status", "")).lower() not in ("success", "sent", "queued"):
            raise SmsError(f"Africa's Talking: {recips[0].get('status')}")
        return recips[0].get("messageId") if recips else None
    if cfg.provider == "http":
        if not cfg.http_url:
            raise SmsError("Enter the gateway URL.")
        headers = {"Content-Type": "application/json"}
        if cfg.http_headers:
            try:
                headers.update(json.loads(cfg.http_headers))
            except json.JSONDecodeError as exc:
                raise SmsError("Headers must be a JSON object.") from exc
        template = cfg.http_body or '{"to": "{to}", "message": "{message}", "sender": "{sender}"}'
        payload = template.replace("{to}", _json_escape(to)).replace("{message}", _json_escape(body)) \
            .replace("{sender}", _json_escape(cfg.sender or ""))
        try:
            json.loads(payload)
        except json.JSONDecodeError as exc:
            raise SmsError("The body template is not valid JSON.") from exc
        resp = requests.post(cfg.http_url, data=payload.encode(), headers=headers, timeout=TIMEOUT)
        if resp.status_code >= 300:
            raise SmsError(f"Gateway HTTP {resp.status_code}: {resp.text[:200]}")
        return None
    raise SmsError("Choose a provider.")


def _json_escape(s: str) -> str:
    return json.dumps(s)[1:-1]


def test_send(cfg: SmsConfig, to: str, channel: str = "sms") -> tuple[bool, str | None]:
    phone = normalize(to, cfg.default_country)
    if phone is None:
        return False, "Enter a valid phone number, e.g. +228 90 12 34 56."
    if cfg.provider == "log":
        db.session.add(SmsMessage(to_phone=phone, channel=channel, kind="test", body=TEXTS["en"]["test"], status="logged"))
        return True, None
    try:
        _dispatch(cfg, phone, TEXTS["en"]["test"], channel)
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:500]


def notify_recipient(doc, r, kind: str, **values) -> None:
    """Send the SMS / WhatsApp counterpart of an e-mail to a recipient who asked for it."""
    channel = r.notify_channel if r.notify_channel in ("sms", "whatsapp") else None
    if kind == "otp":
        channel = channel or "sms"
    if channel is None or not r.phone or not available():
        return
    from . import mailer

    lang = mailer.language_for(r.email, doc.client, r)
    body = text(kind, lang, org=doc.client.name, title=doc.title, **values)
    msg = send(to=r.phone, body=body, kind=kind, channel=channel, client=doc.client, document_id=doc.id)
    if msg is not None:
        audit.record(f"agreement.{kind}_sms", object_type="document", object_id=doc.public_id,
                     client_id=doc.client_id, actor_type="system",
                     details={"recipient": r.email, "channel": msg.channel, "status": msg.status})

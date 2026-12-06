"""Signed webhook notifications to client systems (FR-ADM-04, IR-04).

Two kinds of destination receive each event:
- the `callbackUrl` given when a document was created through the API, and
- every active webhook endpoint the organisation configured in Settings › API & integrations
  (optionally filtered by event).

Each request carries `X-Catics-Event`, `X-Catics-Delivery` and `X-Catics-Signature: sha256=<hmac>`
(HMAC-SHA256 of the raw body with the organisation's webhook secret). Every attempt is logged.
"""
from __future__ import annotations

import json
import time
import uuid

import requests
from flask import current_app

from ..extensions import db
from ..models import Client, Document, WebhookDelivery, WebhookEndpoint, utcnow
from ..security import webhook_signature

TIMEOUT = 10


def build_payload(doc: Document, event: str, **extra) -> dict:
    data = {
        "documentId": doc.public_id,
        "externalReference": doc.external_reference,
        "title": doc.title,
        "status": doc.status,
        "signatoryId": doc.signatory.external_id if doc.signatory else None,
        "signedAt": doc.signed_at.isoformat() if doc.signed_at else None,
        "depositedAt": doc.deposited_at.isoformat() if doc.deposited_at else None,
        "errorCode": doc.error_code,
    }
    if doc.workflow == "agreement":
        data["recipients"] = [{"name": r.name, "email": r.email, "role": r.role, "status": r.status}
                              for r in doc.recipients]
    data.update({k: v for k, v in extra.items() if v is not None})
    return {"event": event, "occurredAt": utcnow().isoformat(), "data": data}


def _post(client: Client, url: str, event: str, body: bytes, *, endpoint_id=None, document_public_id=None,
          attempts: int = 3) -> bool:
    delivery_id = str(uuid.uuid4())
    headers = {"Content-Type": "application/json", "User-Agent": "CATICS-SIGN-Webhook/1.0", "X-Catics-Event": event,
               "X-Catics-Delivery": delivery_id}
    if client.webhook_secret:
        headers["X-Catics-Signature"] = f"sha256={webhook_signature(client.webhook_secret, body)}"
    status, error, ok, tries, started = None, None, False, 0, time.monotonic()
    for attempt in range(1, attempts + 1):
        tries = attempt
        try:
            resp = requests.post(url, data=body, headers=headers, timeout=TIMEOUT)
            status = resp.status_code
            if 200 <= resp.status_code < 300:
                ok, error = True, None
                break
            error = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
        current_app.logger.warning("webhook %s %s failed: %s", event, url, error)
        if attempt < attempts and not current_app.config.get("BACKGROUND_INLINE"):
            time.sleep(2**attempt)
    db.session.add(WebhookDelivery(endpoint_id=endpoint_id, client_id=client.id, url=url[:1000], event=event,
                                   document_public_id=document_public_id, status_code=status, ok=ok, attempts=tries,
                                   duration_ms=int((time.monotonic() - started) * 1000), error=error,
                                   request_body=body.decode()[:4000]))
    if endpoint_id:
        ep = db.session.get(WebhookEndpoint, endpoint_id)
        if ep is not None:
            ep.last_delivery_at, ep.last_status = utcnow(), status
            ep.failures = 0 if ok else (ep.failures or 0) + 1
    db.session.commit()
    return ok


def send(document_id: int, event: str, attempts: int = 3, **extra) -> bool:
    """Notify the document's callback URL and the organisation's endpoints about an event."""
    doc = db.session.get(Document, document_id)
    if doc is None:
        return False
    body = json.dumps(build_payload(doc, event, **extra), separators=(",", ":")).encode()
    if current_app.config.get("BACKGROUND_INLINE"):
        attempts = 1
    results = []
    if doc.callback_url:
        results.append(_post(doc.client, doc.callback_url, event, body, document_public_id=doc.public_id,
                             attempts=attempts))
    endpoints = db.session.query(WebhookEndpoint).filter_by(client_id=doc.client_id, active=True).all()
    for ep in endpoints:
        if ep.wants(event) and ep.url != doc.callback_url:
            results.append(_post(doc.client, ep.url, event, body, endpoint_id=ep.id,
                                 document_public_id=doc.public_id, attempts=attempts))
    return bool(results) and all(results)


def ping(endpoint: WebhookEndpoint) -> bool:
    """Send a test event to one endpoint."""
    body = json.dumps({"event": "ping", "occurredAt": utcnow().isoformat(),
                       "data": {"message": "Test from CATICS-SIGN", "endpointId": endpoint.id}},
                      separators=(",", ":")).encode()
    return _post(endpoint_client(endpoint), endpoint.url, "ping", body, endpoint_id=endpoint.id, attempts=1)


def endpoint_client(endpoint: WebhookEndpoint) -> Client:
    return db.session.get(Client, endpoint.client_id)

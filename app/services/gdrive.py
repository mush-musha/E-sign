"""Google Drive integration (per organisation).

- Connect: OAuth 2.0 web flow with the `drive.file` and `drive.readonly` scopes, offline access;
  the refresh token is stored encrypted in `DriveConnection`.
- Pick: list / search PDFs in the connected Drive and download one to send for signature.
- Save: upload each completed (sealed) document to the chosen folder.

Configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET (Google Cloud console → OAuth client
of type "Web application", redirect URI = PUBLIC_BASE_URL + /integrations/google-drive/callback).
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import requests
from flask import current_app

from .. import audit, storage
from ..extensions import db
from ..models import Client, Document, DriveConnection, _aware, utcnow

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SCOPES = ["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive.readonly",
          "openid", "email"]
TIMEOUT = 30
MAX_DOWNLOAD = 25 * 1024 * 1024


class DriveError(Exception):
    pass


def configured() -> bool:
    cfg = current_app.config
    return bool(cfg.get("GOOGLE_CLIENT_ID") and cfg.get("GOOGLE_CLIENT_SECRET"))


def redirect_uri() -> str:
    return current_app.config.get("GOOGLE_REDIRECT_URI") or \
        f"{current_app.config['PUBLIC_BASE_URL']}/integrations/google-drive/callback"


def connection(client_id: int | None) -> DriveConnection | None:
    if not client_id:
        return None
    c = db.session.query(DriveConnection).filter_by(client_id=client_id).one_or_none()
    return c if c and c.refresh_token else None


# --------------------------------------------------------------------------- OAuth
def authorization_url(state: str) -> str:
    params = {"client_id": current_app.config["GOOGLE_CLIENT_ID"], "redirect_uri": redirect_uri(),
              "response_type": "code", "scope": " ".join(SCOPES), "access_type": "offline",
              "prompt": "consent", "include_granted_scopes": "true", "state": state}
    return f"{AUTH_URL}?{urlencode(params)}"


def _token_request(data: dict) -> dict:
    cfg = current_app.config
    data = {**data, "client_id": cfg["GOOGLE_CLIENT_ID"], "client_secret": cfg["GOOGLE_CLIENT_SECRET"]}
    resp = requests.post(TOKEN_URL, data=data, timeout=TIMEOUT)
    if resp.status_code != 200:
        raise DriveError(f"Google refused the request ({resp.status_code}): {resp.text[:200]}")
    return resp.json()


def _email_from_id_token(id_token: str | None) -> str | None:
    if not id_token or id_token.count(".") != 2:
        return None
    import base64

    payload = id_token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except (ValueError, json.JSONDecodeError):
        return None


def complete_connection(client: Client, code: str, user) -> DriveConnection:
    tok = _token_request({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})
    conn = db.session.query(DriveConnection).filter_by(client_id=client.id).one_or_none() or \
        DriveConnection(client_id=client.id)
    if tok.get("refresh_token"):
        conn.refresh_token = tok["refresh_token"]
    if not conn.refresh_token:
        raise DriveError("Google did not return a refresh token. Remove CATICS-SIGN from your Google account's "
                         "third-party access and connect again.")
    conn.access_token = tok.get("access_token")
    conn.token_expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 3600)) - 60)
    conn.account_email = _email_from_id_token(tok.get("id_token")) or conn.account_email
    conn.connected_by_id, conn.connected_at, conn.last_error = user.id, utcnow(), None
    db.session.add(conn)
    db.session.flush()
    audit.record("integration.drive_connected", object_type="client", object_id=client.id, client_id=client.id,
                 details={"account": conn.account_email})
    db.session.commit()
    return conn


def disconnect(conn: DriveConnection) -> None:
    token = conn.refresh_token
    cid = conn.client_id
    db.session.delete(conn)
    audit.record("integration.drive_disconnected", object_type="client", object_id=cid, client_id=cid)
    db.session.commit()
    if token:
        try:
            requests.post(REVOKE_URL, data={"token": token}, timeout=10)
        except requests.RequestException:
            pass


def _access_token(conn: DriveConnection) -> str:
    if conn.access_token and conn.token_expires_at and utcnow() < _aware(conn.token_expires_at):
        return conn.access_token
    tok = _token_request({"refresh_token": conn.refresh_token, "grant_type": "refresh_token"})
    conn.access_token = tok["access_token"]
    conn.token_expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 3600)) - 60)
    db.session.commit()
    return conn.access_token


def _call(conn: DriveConnection, method: str, url: str, **kw) -> requests.Response:
    headers = kw.pop("headers", {})
    headers["Authorization"] = f"Bearer {_access_token(conn)}"
    try:
        resp = requests.request(method, url, headers=headers, timeout=kw.pop("timeout", TIMEOUT), **kw)
    except requests.RequestException as exc:
        raise DriveError(f"Google Drive is unreachable: {exc}") from exc
    if resp.status_code == 401:  # token revoked or expired early: one refresh and retry
        conn.token_expires_at = None
        headers["Authorization"] = f"Bearer {_access_token(conn)}"
        resp = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kw)
    if resp.status_code >= 400:
        raise DriveError(f"Google Drive error {resp.status_code}: {resp.text[:200]}")
    return resp


# --------------------------------------------------------------------------- files
_QUOTE = re.compile(r"['\\]")


def list_pdfs(conn: DriveConnection, query: str = "", limit: int = 30) -> list[dict]:
    q = "mimeType='application/pdf' and trashed=false"
    if query.strip():
        q += f" and name contains '{_QUOTE.sub(' ', query.strip())[:100]}'"
    resp = _call(conn, "GET", f"{API}/files", params={
        "q": q, "pageSize": min(limit, 100), "orderBy": "modifiedTime desc",
        "fields": "files(id,name,size,modifiedTime,owners(displayName),webViewLink)",
        "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
    return resp.json().get("files", [])


def list_folders(conn: DriveConnection, query: str = "") -> list[dict]:
    q = "mimeType='application/vnd.google-apps.folder' and trashed=false"
    if query.strip():
        q += f" and name contains '{_QUOTE.sub(' ', query.strip())[:100]}'"
    resp = _call(conn, "GET", f"{API}/files", params={"q": q, "pageSize": 50, "orderBy": "name",
                                                       "fields": "files(id,name)"})
    return resp.json().get("files", [])


def download_pdf(conn: DriveConnection, file_id: str) -> tuple[bytes, str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,120}", file_id or ""):
        raise DriveError("Invalid Google Drive file.")
    meta = _call(conn, "GET", f"{API}/files/{file_id}",
                 params={"fields": "id,name,mimeType,size", "supportsAllDrives": "true"}).json()
    if meta.get("mimeType") != "application/pdf":
        raise DriveError("The selected Drive file is not a PDF.")
    if int(meta.get("size") or 0) > MAX_DOWNLOAD:
        raise DriveError("The selected Drive file is too large.")
    resp = _call(conn, "GET", f"{API}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"})
    return resp.content, meta.get("name") or "Document.pdf"


def create_folder(conn: DriveConnection, name: str) -> dict:
    resp = _call(conn, "POST", f"{API}/files", json={"name": name[:200],
                                                    "mimeType": "application/vnd.google-apps.folder"},
                 params={"fields": "id,name"})
    return resp.json()


def upload(conn: DriveConnection, name: str, data: bytes, folder_id: str | None) -> dict:
    meta = {"name": name, "mimeType": "application/pdf"}
    if folder_id:
        meta["parents"] = [folder_id]
    boundary = f"catics{secrets.token_hex(8)}"
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: application/pdf\r\n\r\n").encode() + data + f"\r\n--{boundary}--".encode()
    resp = _call(conn, "POST", UPLOAD, params={"uploadType": "multipart", "fields": "id,name,webViewLink",
                                               "supportsAllDrives": "true"},
                 data=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"}, timeout=120)
    return resp.json()


def _safe_name(doc: Document) -> str:
    base = re.sub(r"[\\/:*?\"<>|]+", "-", doc.title or doc.external_reference or "Document").strip()[:120]
    return f"{base} – signed {(doc.signed_at or utcnow()):%Y-%m-%d}.pdf"


def wants_drive(doc: Document) -> bool:
    opt = (doc.options or {}).get("save_to_drive")
    if opt is not None:
        return bool(opt)
    conn = connection(doc.client_id)
    return bool(conn and conn.auto_save)


def save_signed(document_id: int) -> bool:
    """Upload a completed document to the organisation's Drive folder (background job)."""
    doc = db.session.get(Document, document_id)
    if doc is None or not doc.signed_key or doc.drive_file_id:
        return False
    conn = connection(doc.client_id)
    if conn is None:
        return False
    try:
        info = upload(conn, _safe_name(doc), storage.load(doc.signed_key), conn.folder_id)
    except Exception as exc:  # noqa: BLE001
        conn.last_error = f"{utcnow():%Y-%m-%d %H:%M} UTC – {doc.title}: {exc}"[:1000]
        audit.record("document.drive_saved", object_type="document", object_id=doc.public_id,
                     client_id=doc.client_id, result="failure", actor_type="system", details={"error": str(exc)[:300]})
        db.session.commit()
        from .pki import raise_alert

        raise_alert(f"drive_failed:{doc.public_id}", "warning",
                    f"Could not save \"{doc.title}\" to Google Drive: {str(exc)[:160]}", kind="drive_failed",
                    client_id=doc.client_id)
        return False
    doc.drive_file_id = info.get("id")
    conn.files_saved = (conn.files_saved or 0) + 1
    conn.last_error = None
    audit.record("document.drive_saved", object_type="document", object_id=doc.public_id, client_id=doc.client_id,
                 actor_type="system", details={"file": info.get("id"), "folder": conn.folder_name})
    db.session.commit()
    return True

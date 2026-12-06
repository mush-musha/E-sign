"""Deposit of signed documents on FTP / FTPS / SFTP servers or a directory (FR-DEP-*)."""
from __future__ import annotations

import ftplib
import io
import os
import posixpath
import re
import time
from pathlib import Path

import paramiko
from flask import current_app

from .. import audit, storage
from ..extensions import db
from ..models import DepositLog, DepositTarget, Document, DocumentStatus, utcnow
from ..security import sha256_hex
from . import jobs, webhooks
from .pki import raise_alert

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(value: str) -> str:
    return _SAFE.sub("-", value or "").strip("-")[:80] or "na"


def render_name(pattern: str, doc: Document) -> str:
    when = doc.signed_at or utcnow()
    values = {
        "external_ref": _safe(doc.external_reference),
        "document_id": doc.public_id,
        "signatory_id": _safe(doc.signatory.external_id),
        "channel": _safe(doc.channel),
        "date": f"{when:%Y%m%d}",
        "datetime": f"{when:%Y%m%d-%H%M%S}",
        "yyyy": f"{when:%Y}",
        "mm": f"{when:%m}",
        "dd": f"{when:%d}",
    }
    try:
        return pattern.format(**values)
    except (KeyError, IndexError, ValueError):
        return f"{values['external_ref']}_{doc.public_id}_{values['date']}.pdf"


def remote_location(target: DepositTarget, doc: Document) -> tuple[str, str]:
    folder = target.remote_path or "/"
    if target.subfolder_pattern:
        folder = posixpath.join(folder, render_name(target.subfolder_pattern, doc))
    filename = posixpath.basename(render_name(target.filename_pattern, doc)) or f"{doc.public_id}.pdf"
    return folder, filename


# --------------------------------------------------------------------------- transports
def _put_directory(target: DepositTarget, folder: str, filename: str, data: bytes) -> str:
    base = Path(folder)
    base.mkdir(parents=True, exist_ok=True)
    path = base / filename
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return str(path)


def _load_pkey(text: str) -> paramiko.PKey:
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key(io.StringIO(text))
        except (paramiko.SSHException, ValueError):
            continue
    raise ValueError("Unsupported or invalid SSH private key")


def _put_sftp(target: DepositTarget, folder: str, filename: str, data: bytes) -> str:
    transport = paramiko.Transport((target.host, target.port or 22))
    transport.banner_timeout = 20
    try:
        if target.private_key:
            transport.connect(username=target.username, pkey=_load_pkey(target.private_key))
        else:
            transport.connect(username=target.username, password=target.password)
        sftp = paramiko.SFTPClient.from_transport(transport)
        path = ""
        for part in [p for p in folder.split("/") if p]:
            path = f"{path}/{part}" if (path or folder.startswith("/")) else part
            try:
                sftp.stat(path)
            except FileNotFoundError:
                sftp.mkdir(path)
        remote = posixpath.join(folder, filename)
        tmp = remote + ".part"
        sftp.putfo(io.BytesIO(data), tmp)
        try:
            sftp.posix_rename(tmp, remote)
        except (OSError, paramiko.SSHException):
            sftp.rename(tmp, remote)
        return remote
    finally:
        transport.close()


def _put_ftp(target: DepositTarget, folder: str, filename: str, data: bytes) -> str:
    tls = target.kind == "ftps"
    ftp = ftplib.FTP_TLS(timeout=30) if tls else ftplib.FTP(timeout=30)
    try:
        ftp.connect(target.host, target.port or 21)
        ftp.login(target.username or "anonymous", target.password or "")
        if tls:
            ftp.prot_p()
        if folder.startswith("/"):
            ftp.cwd("/")
        for part in [p for p in folder.split("/") if p]:
            try:
                ftp.cwd(part)
            except ftplib.error_perm:
                ftp.mkd(part)
                ftp.cwd(part)
        ftp.storbinary(f"STOR {filename}", io.BytesIO(data))
        return posixpath.join(folder, filename)
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            ftp.close()


TRANSPORTS = {"directory": _put_directory, "sftp": _put_sftp, "ftp": _put_ftp, "ftps": _put_ftp}


def test_connection(target: DepositTarget) -> tuple[bool, str]:
    """Upload and keep a tiny probe file to check credentials and permissions."""
    try:
        folder = target.remote_path or "/"
        where = TRANSPORTS[target.kind](target, folder, ".catics-sign-probe", b"ok")
        return True, f"Wrote probe file {where}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- orchestration
def schedule(document_id: int) -> None:
    jobs.submit(deposit_with_retries, document_id)


def deposit_with_retries(document_id: int) -> bool:
    cfg = current_app.config
    max_attempts = cfg["DEPOSIT_MAX_ATTEMPTS"]
    backoff = cfg["DEPOSIT_BACKOFF_SECONDS"]
    for attempt in range(1, max_attempts + 1):
        ok, final = deposit_once(document_id, attempt, is_last=attempt == max_attempts)
        if ok or final:
            return ok
        if not cfg.get("BACKGROUND_INLINE"):
            time.sleep(backoff * (2 ** (attempt - 1)))
    return False


def deposit_once(document_id: int, attempt: int = 1, is_last: bool = True) -> tuple[bool, bool]:
    """Try one upload. Returns (succeeded, stop_retrying)."""
    doc = db.session.get(Document, document_id)
    if doc is None or not doc.signed_key:
        return False, True
    target = doc.deposit_target
    if target is None or not target.active:
        return False, True

    data = storage.load(doc.signed_key)
    folder, filename = remote_location(target, doc)
    try:
        where = TRANSPORTS[target.kind](target, folder, filename, data)
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        db.session.add(DepositLog(document_id=doc.id, target_id=target.id, attempt=attempt, status="failed",
                                  remote_file=posixpath.join(folder, filename), message=msg[:2000]))
        if is_last:
            doc.status = DocumentStatus.DEPOSIT_FAILED
            doc.error_code = "DEPOSIT_FAILED"
            doc.error_message = msg[:2000]
            audit.record("document.deposit", object_type="document", object_id=doc.public_id, result="failure",
                         details={"target": target.name, "attempts": attempt, "error": msg[:300]}, actor_type="system")
        db.session.commit()
        if is_last:
            raise_alert(f"deposit_failed:{doc.public_id}:{attempt}:{doc.deposit_logs[0].id if doc.deposit_logs else 0}",
                        "critical", f"Deposit of document {doc.public_id} to '{target.name}' failed after {attempt} attempts: {msg[:200]}",
                        kind="deposit_failed", client_id=doc.client_id)
            webhooks.send(doc.id, "document.deposit_failed", attempts=1 if current_app.config.get("BACKGROUND_INLINE") else 3)
        return False, is_last

    doc.status = DocumentStatus.DEPOSITED
    doc.deposited_at = utcnow()
    doc.error_code = None
    doc.error_message = None
    db.session.add(DepositLog(document_id=doc.id, target_id=target.id, attempt=attempt, status="success",
                              remote_file=where, size_bytes=len(data), sha256=sha256_hex(data)))
    audit.record("document.deposit", object_type="document", object_id=doc.public_id,
                 details={"target": target.name, "file": where, "attempt": attempt}, actor_type="system")
    db.session.commit()
    webhooks.send(doc.id, "document.deposited", attempts=1 if current_app.config.get("BACKGROUND_INLINE") else 3)
    return True, True

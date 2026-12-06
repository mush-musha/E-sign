"""Encrypted file storage for original and signed documents (NFR-SEC-04)."""
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app

from .security import decrypt_bytes, encrypt_bytes


def _root() -> Path:
    root = Path(current_app.config["STORAGE_DIR"])
    root.mkdir(parents=True, exist_ok=True)
    return root


def save(data: bytes, kind: str) -> str:
    """Encrypt and store bytes; return the storage key."""
    now = datetime.now(timezone.utc)
    key = f"{kind}/{now:%Y/%m}/{uuid.uuid4().hex}.bin"
    path = _root() / key
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(encrypt_bytes(data))
    os.replace(tmp, path)
    return key


def load(key: str) -> bytes:
    path = (_root() / key).resolve()
    if _root().resolve() not in path.parents:
        raise ValueError("invalid storage key")
    return decrypt_bytes(path.read_bytes())


def delete(key: str) -> None:
    path = _root() / key
    if path.exists():
        path.unlink()

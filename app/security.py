"""Encryption at rest, API tokens, secrets and webhook signatures."""
import base64
import hashlib
import hmac
import secrets

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.types import String, TypeDecorator

_fernet_cache: dict[str, Fernet] = {}


def fernet() -> Fernet:
    key = current_app.config["ENCRYPTION_KEY"]
    if not key:
        # Derive a stable key from SECRET_KEY so development works out of the box.
        digest = hashlib.sha256(current_app.config["SECRET_KEY"].encode()).digest()
        key = base64.urlsafe_b64encode(digest).decode()
    if key not in _fernet_cache:
        _fernet_cache[key] = Fernet(key.encode() if isinstance(key, str) else key)
    return _fernet_cache[key]


def encrypt_bytes(data: bytes) -> bytes:
    return fernet().encrypt(data)


def decrypt_bytes(token: bytes) -> bytes:
    return fernet().decrypt(token)


class EncryptedString(TypeDecorator):
    """Column type that transparently encrypts personal data (NFR-SEC-04)."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None or value == "":
            return value
        return encrypt_bytes(str(value).encode()).decode()

    def process_result_value(self, value, dialect):
        if value is None or value == "":
            return value
        try:
            return decrypt_bytes(value.encode()).decode()
        except InvalidToken:
            current_app.logger.error("Could not decrypt a stored value: ENCRYPTION_KEY/SECRET_KEY changed?")
            return None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_secret(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _token_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="api-access-token")


def issue_access_token(client_id: int) -> str:
    return _token_serializer().dumps({"cid": client_id})


def read_access_token(token: str) -> int | None:
    try:
        data = _token_serializer().loads(token, max_age=current_app.config["TOKEN_TTL_SECONDS"])
        return int(data["cid"])
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        return None


def webhook_signature(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

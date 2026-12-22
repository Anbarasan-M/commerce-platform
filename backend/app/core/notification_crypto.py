"""Application-level Fernet (AES-128-CBC + HMAC-SHA256) encryption for sensitive outbox payloads.

Used strictly for short-lived identity delivery material (password-reset and email-verification
tokens) stored inside `NotificationOutbox.encrypted_secret_payload` so raw tokens never appear
in plaintext database payloads, logs, monitoring responses, or error messages.
"""

import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


class NotificationEncryptionError(RuntimeError):
    """Raised when encryption/decryption configuration is missing or ciphertext is invalid."""


def generate_encryption_key() -> str:
    """Generate a URL-safe base64-encoded 32-byte Fernet key."""
    return Fernet.generate_key().decode("ascii")


def _get_fernet(encryption_key: str | None = None) -> Fernet:
    raw_key = encryption_key if encryption_key is not None else settings.NOTIFICATION_ENCRYPTION_KEY
    if not raw_key or not raw_key.strip():
        raise NotificationEncryptionError(
            "NOTIFICATION_ENCRYPTION_KEY is not configured; cannot encrypt or decrypt sensitive notification payloads"
        )
    try:
        return Fernet(raw_key.strip().encode("ascii"))
    except Exception as exc:
        raise NotificationEncryptionError(
            "NOTIFICATION_ENCRYPTION_KEY is not a valid Fernet key"
        ) from exc


def encrypt_secret_payload(
    secret_data: dict[str, Any],
    *,
    encryption_key: str | None = None,
) -> str:
    """Encrypt a JSON-serializable secret dictionary into a Fernet token string."""
    if not isinstance(secret_data, dict):
        raise TypeError("secret_data must be a dict")
    fernet = _get_fernet(encryption_key)
    serialized = json.dumps(secret_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return fernet.encrypt(serialized).decode("ascii")


def decrypt_secret_payload(
    ciphertext: str,
    *,
    encryption_key: str | None = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Decrypt a Fernet ciphertext back into its original dictionary without echoing secrets."""
    if not ciphertext or not ciphertext.strip():
        raise NotificationEncryptionError("Encrypted notification payload is empty")
    fernet = _get_fernet(encryption_key)
    try:
        plaintext = fernet.decrypt(ciphertext.strip().encode("ascii"), ttl=ttl_seconds)
    except InvalidToken as exc:
        raise NotificationEncryptionError(
            "Failed to decrypt notification secret payload (invalid key, corrupted, or expired)"
        ) from exc
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise NotificationEncryptionError("Decrypted notification secret payload must be a dict")
    return data

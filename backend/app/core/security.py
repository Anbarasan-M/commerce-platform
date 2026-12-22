import hashlib
import hmac
import re
import secrets

from pwdlib import PasswordHash

from app.core.config import settings

password_hash = PasswordHash.recommended()

_UPPER_RE = re.compile(r"[A-Z]")
_LOWER_RE = re.compile(r"[a-z]")
_DIGIT_RE = re.compile(r"[0-9]")
_SPECIAL_RE = re.compile(r"[^A-Za-z0-9\s]")


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(
    plain_password: str,
    hashed_password: str
) -> bool:
    return password_hash.verify(
        plain_password,
        hashed_password
    )


def validate_password_policy(password: str) -> None:
    """Enforce the platform password policy without logging or echoing the password."""
    min_len = max(8, settings.PASSWORD_MIN_LENGTH)
    max_len = max(min_len, settings.PASSWORD_MAX_LENGTH)

    if not password or not password.strip():
        raise ValueError("Password cannot be blank")
    if len(password) < min_len:
        raise ValueError(f"Password must be at least {min_len} characters long")
    if len(password) > max_len:
        raise ValueError(f"Password cannot exceed {max_len} characters")
    if (
        not _UPPER_RE.search(password)
        or not _LOWER_RE.search(password)
        or not _DIGIT_RE.search(password)
        or not _SPECIAL_RE.search(password)
    ):
        raise ValueError(
            "Password must contain at least one uppercase letter, one lowercase letter, "
            "one digit, and one special character"
        )


def generate_opaque_token() -> str:
    """Generate a cryptographically secure URL-safe opaque token (384 bits of entropy)."""
    return secrets.token_urlsafe(48)


def hash_opaque_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest (64 lowercase chars) for safe persistent token storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_hash_equal(expected_hash: str, candidate_hash: str) -> bool:
    return hmac.compare_digest(expected_hash, candidate_hash)

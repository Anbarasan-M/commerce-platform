"""Transactional notification outbox enqueue service (R6-1).

All enqueue functions participate in the caller's open SQLAlchemy transaction and NEVER
commit or call an external email provider directly. If the business transaction rolls back,
no NotificationOutbox row is persisted.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.notification_crypto import encrypt_secret_payload
from app.models.notification_outbox import NOTIFICATION_CHANNELS, NotificationOutbox
from app.services.notification_templates import TEMPLATE_REGISTRY, UnknownTemplateError

_FORBIDDEN_PLAINTEXT_KEY_TOKENS = (
    "secret",
    "token",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "signature",
    "credential",
)


def _normalize_payload_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=timezone.utc).isoformat()
            if value.tzinfo is None
            else value.astimezone(timezone.utc).isoformat()
        )
    if isinstance(value, float):
        return str(value)
    if isinstance(value, dict):
        return sanitize_notification_payload(value)
    if isinstance(value, (list, tuple)):
        return [_normalize_payload_value(v) for v in value]
    return str(value)


def sanitize_notification_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize public template payload, rejecting sensitive key names."""
    if not payload:
        return {}
    cleaned: dict[str, Any] = {}
    for raw_key, raw_val in payload.items():
        key = str(raw_key).strip()
        key_lower = key.lower()
        if any(tok in key_lower for tok in _FORBIDDEN_PLAINTEXT_KEY_TOKENS):
            raise ValueError(
                f"Sensitive field {key!r} must be passed via secret_payload, never plaintext payload"
            )
        cleaned[key] = _normalize_payload_value(raw_val)
    return cleaned


def enqueue_notification_in_tx(
    db: Session,
    *,
    idempotency_key: str,
    event_type: str,
    template_key: str,
    recipient_address: str,
    payload: dict[str, Any] | None = None,
    secret_payload: dict[str, Any] | None = None,
    recipient_user_id: UUID | None = None,
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    channel: str = "email",
    max_attempts: int | None = None,
    encryption_key: str | None = None,
) -> tuple[NotificationOutbox, bool]:
    """Idempotently enqueue a notification outbox row inside the caller's open transaction.

    Returns (row, created) where created=False when an existing row matched idempotency_key.
    Does NOT commit.
    """
    clean_idem = (idempotency_key or "").strip()
    if not clean_idem:
        raise ValueError("idempotency_key cannot be blank")
    if len(clean_idem) > 200:
        raise ValueError("idempotency_key cannot exceed 200 characters")

    clean_event = (event_type or "").strip()
    if not clean_event:
        raise ValueError("event_type cannot be blank")

    clean_channel = (channel or "email").strip().lower()
    if clean_channel not in NOTIFICATION_CHANNELS:
        raise ValueError(f"Unsupported notification channel: {channel!r}")

    clean_template = (template_key or "").strip()
    if clean_template not in TEMPLATE_REGISTRY:
        raise UnknownTemplateError(f"Unknown notification template: {template_key!r}")

    clean_recipient = (recipient_address or "").strip().lower()
    if not clean_recipient or "@" not in clean_recipient:
        raise ValueError("A valid recipient email address is required")

    safe_payload = sanitize_notification_payload(payload)
    encrypted_secret = (
        encrypt_secret_payload(secret_payload, encryption_key=encryption_key)
        if secret_payload is not None
        else None
    )

    eff_max_attempts = int(
        max_attempts if max_attempts is not None else settings.NOTIFICATION_MAX_ATTEMPTS
    )
    if eff_max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    now = datetime.now(timezone.utc)
    values = {
        "id": uuid4(),
        "idempotency_key": clean_idem,
        "event_type": clean_event[:80],
        "channel": clean_channel,
        "template_key": clean_template[:80],
        "recipient_user_id": recipient_user_id,
        "recipient_address": clean_recipient[:255],
        "entity_type": entity_type[:50] if entity_type else None,
        "entity_id": entity_id,
        "payload": safe_payload,
        "encrypted_secret_payload": encrypted_secret,
        "status": "pending",
        "attempt_count": 0,
        "max_attempts": eff_max_attempts,
        "next_retry_at": None,
        "locked_until": None,
        "lease_token": None,
        "sent_at": None,
        "dead_lettered_at": None,
        "last_error": None,
        "created_at": now,
        "updated_at": now,
    }

    dialect_name = db.get_bind().dialect.name
    inserted = False
    if dialect_name == "postgresql":
        res = db.execute(
            pg_insert(NotificationOutbox)
            .values(**values)
            .on_conflict_do_nothing(
                constraint="uq_notification_outbox_idempotency_key"
            )
            .returning(NotificationOutbox.id)
        )
        inserted = res.scalar_one_or_none() is not None
        db.flush()
    elif dialect_name == "sqlite":
        res = db.execute(
            sqlite_insert(NotificationOutbox)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(NotificationOutbox.id)
        )
        inserted = res.scalar_one_or_none() is not None
        db.flush()
    else:
        existing = db.execute(
            select(NotificationOutbox).where(
                NotificationOutbox.idempotency_key == clean_idem
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False
        row = NotificationOutbox(**values)
        db.add(row)
        db.flush()
        return row, True

    row = db.execute(
        select(NotificationOutbox).where(
            NotificationOutbox.idempotency_key == clean_idem
        )
    ).scalar_one()
    return row, inserted

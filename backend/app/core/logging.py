from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
import json
import logging
import logging.config
import re
from typing import Any, Iterator
import uuid

from app.core.config import settings

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)

SENSITIVE_KEYS = frozenset(
    {
        "password",
        "password_hash",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "signature",
        "x_razorpay_signature",
        "razorpay_signature",
        "razorpay_key_secret",
        "razorpay_webhook_secret",
        "jwt_secret_key",
        "notification_encryption_key",
        "encrypted_secret_payload",
        "smtp_password",
        "email_http_api_key",
        "api_key",
        "reset_token",
        "verification_token",
        "raw_token",
        "provider_secret",
        "email",
        "customer_email",
        "customer_phone",
        "phone",
        "shipping_address",
        "card",
        "card_number",
        "cvv",
    }
)

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
        "request_id",
    }
)


_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(raw_request_id: str | None) -> str:
    """Return a validated incoming request ID or generate a fresh UUID hex."""
    candidate = (raw_request_id or "").strip()
    if candidate and _VALID_REQUEST_ID_RE.match(candidate):
        return candidate
    return uuid.uuid4().hex


def get_request_id() -> str | None:
    return request_id_ctx.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    return request_id_ctx.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    request_id_ctx.reset(token)


@contextmanager
def correlation_scope(correlation_id: str) -> Iterator[str]:
    """Bind a correlation/request ID for the duration of a block or background job."""
    token = set_request_id(correlation_id)
    try:
        yield correlation_id
    finally:
        reset_request_id(token)


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (
                "[REDACTED]"
                if str(k).lower() in SENSITIVE_KEYS
                else _redact_value(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


class RequestContextFilter(logging.Filter):
    """Attach the active request_id from ContextVar to every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id") or record.request_id is None:
            record.request_id = get_request_id()
        return True


class SensitiveDataFilter(logging.Filter):
    """Redact sensitive keys in extra attributes before formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key in list(record.__dict__.keys()):
            if key in _STANDARD_RECORD_ATTRS:
                continue
            if key.lower() in SENSITIVE_KEYS:
                record.__dict__[key] = "[REDACTED]"
            else:
                record.__dict__[key] = _redact_value(record.__dict__[key])
        return True


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON with structured context."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        request_id = getattr(record, "request_id", None)
        if request_id:
            payload["request_id"] = request_id

        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_logging(
    *,
    level: str | None = None,
    log_format: str | None = None,
) -> None:
    """Configure application-wide structured logging."""
    resolved_level = (level or settings.LOG_LEVEL).upper()
    resolved_format = (log_format or settings.LOG_FORMAT).lower()
    formatter_name = "json" if resolved_format == "json" else "text"

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "request_context": {"()": RequestContextFilter},
                "sensitive_data": {"()": SensitiveDataFilter},
            },
            "formatters": {
                "json": {"()": JsonFormatter},
                "text": {
                    "format": "%(asctime)s %(levelname)s [%(name)s] [request_id=%(request_id)s] %(message)s"
                },
            },
            "handlers": {
                "default": {
                    "class": "logging.StreamHandler",
                    "formatter": formatter_name,
                    "filters": ["request_context", "sensitive_data"],
                }
            },
            "root": {
                "level": resolved_level,
                "handlers": ["default"],
            },
        }
    )

"""Provider-independent email delivery abstraction with retry error classification.

Supports:
  - `console`: safe local development logger (never logs HTML bodies or secret tokens)
  - `memory`: in-process capture list for automated tests (zero network calls)
  - `smtp`: stdlib smtplib with TLS/SSL and explicit timeouts
  - `http`: httpx JSON POST relay (Resend/Postmark/generic HTTP APIs) with explicit timeouts
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage as StdEmailMessage
from email.utils import formataddr
import logging
import smtplib
import threading
from typing import Any, Protocol
import uuid

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(RuntimeError):
    """Base error for email delivery failures."""


class TransientEmailError(EmailDeliveryError):
    """Temporary provider failure (timeout, 429, 5xx, network reset) -> safe to retry."""


class PermanentEmailError(EmailDeliveryError):
    """Non-retryable failure (invalid recipient, bad credentials, 4xx rejection) -> dead-letter."""


@dataclass(frozen=True)
class EmailMessage:
    to_address: str
    subject: str
    text_body: str
    html_body: str
    from_address: str
    from_name: str
    event_type: str
    idempotency_key: str
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EmailSendResult:
    provider: str
    provider_message_id: str
    accepted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class EmailProvider(Protocol):
    name: str

    def send(self, message: EmailMessage) -> EmailSendResult:
        ...


class ConsoleEmailProvider:
    """Development provider that records delivery metadata only (never body/secrets)."""

    name = "console"

    def send(self, message: EmailMessage) -> EmailSendResult:
        msg_id = f"console-{uuid.uuid4().hex[:16]}"
        logger.info(
            "Email dispatched via console provider",
            extra={
                "provider": self.name,
                "provider_message_id": msg_id,
                "event_type": message.event_type,
                "idempotency_key": message.idempotency_key,
            },
        )
        return EmailSendResult(provider=self.name, provider_message_id=msg_id)


class InMemoryEmailProvider:
    """Thread-safe test provider capturing sent EmailMessage objects."""

    name = "memory"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sent_messages: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> EmailSendResult:
        msg_id = f"mem-{uuid.uuid4().hex[:16]}"
        with self._lock:
            self.sent_messages.append(message)
        return EmailSendResult(provider=self.name, provider_message_id=msg_id)

    def clear(self) -> None:
        with self._lock:
            self.sent_messages.clear()


class SmtpEmailProvider:
    """Production SMTP email provider using stdlib smtplib with explicit timeout & TLS."""

    name = "smtp"

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = True,
        use_ssl: bool = False,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not host or not host.strip():
            raise ValueError("SMTP_HOST is required when EMAIL_PROVIDER=smtp")
        if use_tls and use_ssl:
            raise ValueError("Configure either SMTP_USE_TLS or SMTP_USE_SSL, not both")
        self.host = host.strip()
        self.port = int(port)
        self.username = username
        self.password = password
        self.use_tls = bool(use_tls)
        self.use_ssl = bool(use_ssl)
        self.timeout_seconds = float(timeout_seconds)

    def send(self, message: EmailMessage) -> EmailSendResult:
        mime = StdEmailMessage()
        mime["Subject"] = message.subject
        mime["From"] = formataddr((message.from_name, message.from_address))
        mime["To"] = message.to_address
        mime["X-Idempotency-Key"] = message.idempotency_key
        mime.set_content(message.text_body)
        mime.add_alternative(message.html_body, subtype="html")

        try:
            smtp_cls = smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP
            with smtp_cls(self.host, self.port, timeout=self.timeout_seconds) as client:
                if self.use_tls:
                    client.starttls()
                if self.username and self.password:
                    client.login(self.username, self.password)
                client.send_message(mime)
        except smtplib.SMTPRecipientsRefused as exc:
            raise PermanentEmailError(f"Recipient refused by SMTP server: {type(exc).__name__}") from exc
        except smtplib.SMTPAuthenticationError as exc:
            raise PermanentEmailError(f"SMTP authentication failed: {type(exc).__name__}") from exc
        except smtplib.SMTPDataError as exc:
            code = getattr(exc, "smtp_code", 0) or 0
            if 400 <= code < 500:
                raise TransientEmailError(f"Transient SMTP data error ({code})") from exc
            raise PermanentEmailError(f"Permanent SMTP data error ({code})") from exc
        except (smtplib.SMTPException, TimeoutError, OSError) as exc:
            raise TransientEmailError(f"Transient SMTP failure: {type(exc).__name__}") from exc

        return EmailSendResult(
            provider=self.name,
            provider_message_id=f"smtp-{uuid.uuid4().hex[:16]}",
        )


class HttpEmailProvider:
    """Production HTTP API email provider using httpx with explicit connect/read timeouts."""

    name = "http"

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not endpoint or not endpoint.strip():
            raise ValueError("EMAIL_HTTP_ENDPOINT is required when EMAIL_PROVIDER=http")
        if not api_key or not api_key.strip():
            raise ValueError("EMAIL_HTTP_API_KEY is required when EMAIL_PROVIDER=http")
        self.endpoint = endpoint.strip()
        self.api_key = api_key.strip()
        self.timeout_seconds = float(timeout_seconds)

    def send(self, message: EmailMessage) -> EmailSendResult:
        payload: dict[str, Any] = {
            "from": formataddr((message.from_name, message.from_address)),
            "to": [message.to_address],
            "subject": message.subject,
            "text": message.text_body,
            "html": message.html_body,
            "headers": {"X-Idempotency-Key": message.idempotency_key},
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Idempotency-Key": message.idempotency_key,
        }
        try:
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(self.timeout_seconds, 5.0))
            response = httpx.post(self.endpoint, json=payload, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise TransientEmailError("Email HTTP provider timed out") from exc
        except httpx.RequestError as exc:
            raise TransientEmailError(f"Email HTTP connection error: {type(exc).__name__}") from exc

        if 200 <= response.status_code < 300:
            provider_id = f"http-{uuid.uuid4().hex[:16]}"
            try:
                body = response.json()
                if isinstance(body, dict) and body.get("id"):
                    provider_id = str(body["id"])[:120]
            except ValueError:
                pass
            return EmailSendResult(provider=self.name, provider_message_id=provider_id)

        if response.status_code == 429 or response.status_code >= 500:
            raise TransientEmailError(f"Email HTTP provider transient status {response.status_code}")

        raise PermanentEmailError(f"Email HTTP provider rejected message with status {response.status_code}")


_TEST_MEMORY_PROVIDER = InMemoryEmailProvider()


def get_in_memory_email_provider() -> InMemoryEmailProvider:
    return _TEST_MEMORY_PROVIDER


def get_email_provider() -> EmailProvider:
    """Resolve the configured EmailProvider from environment settings."""
    provider_name = (settings.EMAIL_PROVIDER or "console").strip().lower()
    if provider_name == "console":
        return ConsoleEmailProvider()
    if provider_name == "memory":
        return _TEST_MEMORY_PROVIDER
    if provider_name == "smtp":
        return SmtpEmailProvider(
            host=settings.SMTP_HOST or "",
            port=settings.SMTP_PORT,
            username=settings.SMTP_USERNAME,
            password=settings.SMTP_PASSWORD,
            use_tls=settings.SMTP_USE_TLS,
            use_ssl=settings.SMTP_USE_SSL,
            timeout_seconds=settings.EMAIL_TIMEOUT_SECONDS,
        )
    if provider_name == "http":
        return HttpEmailProvider(
            endpoint=settings.EMAIL_HTTP_ENDPOINT or "",
            api_key=settings.EMAIL_HTTP_API_KEY or "",
            timeout_seconds=settings.EMAIL_TIMEOUT_SECONDS,
        )
    raise ValueError(f"Unsupported EMAIL_PROVIDER: {settings.EMAIL_PROVIDER!r}")

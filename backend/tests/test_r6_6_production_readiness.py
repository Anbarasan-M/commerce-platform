from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import uuid

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from app.core.config import Settings
from app.core.logging import SensitiveDataFilter
from app.models.notification_outbox import NotificationOutbox
from app.models.user_role import UserRole
from app.models.worker_job_run import WorkerJobRun
from app.services.job_monitoring_service import TRACKED_JOB_NAMES

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _base_prod_settings(**overrides):
    data = {
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql+psycopg://u:p@db:5432/prod",
        "JWT_SECRET_KEY": "A" * 48,
        "RAZORPAY_KEY_ID": "rzp_live_ABCDEF123456",
        "RAZORPAY_KEY_SECRET": "live_secret_value_12345",
        "RAZORPAY_WEBHOOK_SECRET": "whsec_live_value_1234567890",
        "NOTIFICATION_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "EMAIL_PROVIDER": "smtp",
        "SMTP_HOST": "smtp.prod.example.com",
        "SMTP_PORT": 587,
        "SMTP_USE_TLS": True,
        "SMTP_USE_SSL": False,
    }
    data.update(overrides)
    return data


def test_monitoring_notifications_rbac_counts_and_no_secret_leak(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    admin = create_marketplace_admin(email="r66_admin@example.com")
    seller = create_user(email="r66_seller@example.com")
    inactive_admin = create_user(email="r66_inact@example.com", is_active=False)
    db_session.add(UserRole(user_id=inactive_admin.id, role="MARKETPLACE_ADMIN"))
    db_session.commit()

    # Auth enforcement
    assert client.get("/monitoring/notifications").status_code == 401
    assert client.get("/monitoring/notifications", headers=auth_headers(seller)).status_code == 403
    assert client.get("/monitoring/notifications", headers=auth_headers(inactive_admin)).status_code == 403

    now = datetime.now(timezone.utc)
    secret_marker = "TOP_SECRET_CIPHERTEXT_MARKER_999"
    recipient_marker = "private-buyer-r66@example.com"
    payload_marker = "ORD-PRIVATE-PAYLOAD-777"

    db_session.add_all(
        [
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-pend-{uuid.uuid4().hex[:8]}",
                event_type="order.placed",
                channel="email",
                template_key="order_placed",
                recipient_address=recipient_marker,
                payload={"order_number": payload_marker},
                encrypted_secret_payload=secret_marker,
                status="pending",
                attempt_count=0,
                max_attempts=5,
                created_at=now - timedelta(seconds=120),
                updated_at=now - timedelta(seconds=120),
            ),
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-proc-{uuid.uuid4().hex[:8]}",
                event_type="order.placed",
                channel="email",
                template_key="order_placed",
                recipient_address=recipient_marker,
                payload={},
                status="processing",
                attempt_count=0,
                max_attempts=5,
                locked_until=now + timedelta(seconds=60),
                lease_token="active-tok",
                created_at=now - timedelta(seconds=30),
                updated_at=now,
            ),
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-exp-{uuid.uuid4().hex[:8]}",
                event_type="order.placed",
                channel="email",
                template_key="order_placed",
                recipient_address=recipient_marker,
                payload={},
                status="processing",
                attempt_count=0,
                max_attempts=5,
                locked_until=now - timedelta(seconds=30),
                lease_token="crashed-tok",
                created_at=now - timedelta(seconds=90),
                updated_at=now,
            ),
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-retry-{uuid.uuid4().hex[:8]}",
                event_type="payment.captured",
                channel="email",
                template_key="payment_captured",
                recipient_address=recipient_marker,
                payload={},
                status="retry_scheduled",
                attempt_count=1,
                max_attempts=5,
                last_error="TransientEmailError: timeout",
                next_retry_at=now + timedelta(seconds=60),
                created_at=now - timedelta(seconds=60),
                updated_at=now,
            ),
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-sent-{uuid.uuid4().hex[:8]}",
                event_type="shipment.shipped",
                channel="email",
                template_key="shipment_shipped",
                recipient_address=recipient_marker,
                payload={},
                status="sent",
                attempt_count=1,
                max_attempts=5,
                sent_at=now,
                created_at=now - timedelta(seconds=20),
                updated_at=now,
            ),
            NotificationOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"r66-dead-{uuid.uuid4().hex[:8]}",
                event_type="password.reset",
                channel="email",
                template_key="password_reset",
                recipient_address=recipient_marker,
                payload={},
                encrypted_secret_payload=None,
                status="dead_lettered",
                attempt_count=5,
                max_attempts=5,
                last_error="PermanentEmailError: refused",
                dead_lettered_at=now,
                created_at=now - timedelta(seconds=45),
                updated_at=now,
            ),
            WorkerJobRun(
                job_name="notification_worker",
                worker_id="notif-test-1",
                status="succeeded",
                started_at=now - timedelta(seconds=5),
                completed_at=now - timedelta(seconds=4),
                heartbeat_at=now - timedelta(seconds=4),
                lease_expires_at=now + timedelta(seconds=300),
            ),
        ]
    )
    db_session.commit()

    resp = client.get("/monitoring/notifications", headers=auth_headers(admin))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_notifications"] == 6
    assert body["pending_count"] == 1
    assert body["processing_count"] == 1
    assert body["expired_lease_count"] == 1
    assert body["retry_scheduled_count"] == 1
    assert body["sent_count"] == 1
    assert body["dead_lettered_count"] == 1
    assert body["oldest_pending_age_seconds"] is not None
    assert body["oldest_pending_age_seconds"] >= 115.0
    assert len(body["recent_failures"]) == 2
    assert body["worker"]["status"] == "healthy"

    # Zero leakage of payloads, secrets, or recipient email addresses
    raw_text = resp.text
    assert secret_marker not in raw_text
    assert recipient_marker not in raw_text
    assert payload_marker not in raw_text


def test_health_tracks_notification_worker_and_preserves_live_ready(
    client: TestClient,
    db_session,
):
    now = datetime.now(timezone.utc)
    for job_name in TRACKED_JOB_NAMES:
        db_session.add(
            WorkerJobRun(
                job_name=job_name,
                worker_id=f"w-{job_name}",
                status="succeeded",
                started_at=now - timedelta(seconds=5),
                completed_at=now - timedelta(seconds=4),
                heartbeat_at=now - timedelta(seconds=4),
                lease_expires_at=now + timedelta(seconds=300),
            )
        )
    db_session.commit()

    assert "notification_worker" in TRACKED_JOB_NAMES
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "healthy"
    assert health.json()["components"]["notification_worker"]["status"] == "healthy"

    # /health/live and /health/ready remain worker-independent
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200


def test_production_config_safety_validation():
    # Valid SMTP production config
    s_smtp = Settings(_env_file=None, **_base_prod_settings())
    assert s_smtp.ENVIRONMENT == "production"

    # Valid HTTP production config
    s_http = Settings(
        _env_file=None,
        **_base_prod_settings(
            EMAIL_PROVIDER="http",
            EMAIL_HTTP_ENDPOINT="https://api.email.example.com/v1/send",
            EMAIL_HTTP_API_KEY="live_email_key_123",
        ),
    )
    assert s_http.EMAIL_PROVIDER == "http"

    bad_overrides = [
        {"JWT_SECRET_KEY": "short"},
        {"JWT_SECRET_KEY": "replace-with-a-strong-secret-key-1234567890"},
        {"RAZORPAY_WEBHOOK_SECRET": None},
        {"RAZORPAY_KEY_ID": "rzp_test_123456"},
        {"EMAIL_PROVIDER": "console"},
        {"EMAIL_PROVIDER": "memory"},
        {"NOTIFICATION_ENCRYPTION_KEY": None},
        {"NOTIFICATION_ENCRYPTION_KEY": "not-a-valid-fernet-key"},
        {"EMAIL_PROVIDER": "smtp", "SMTP_HOST": None},
        {"EMAIL_PROVIDER": "smtp", "SMTP_USE_TLS": True, "SMTP_USE_SSL": True},
        {
            "EMAIL_PROVIDER": "http",
            "EMAIL_HTTP_ENDPOINT": "http://insecure.example.com/send",
            "EMAIL_HTTP_API_KEY": "live_key",
        },
        {
            "EMAIL_PROVIDER": "http",
            "EMAIL_HTTP_ENDPOINT": "https://api.example.com/send",
            "EMAIL_HTTP_API_KEY": None,
        },
    ]
    for override in bad_overrides:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **_base_prod_settings(**override))


def test_docker_compose_and_env_example_include_all_six_workers():
    compose_text = (_BACKEND_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    for required in (
        "postgres:",
        "migrate:",
        "api:",
        "webhook-worker:",
        "reconciliation-worker:",
        "reservation-expiry-worker:",
        "settlement-audit-worker:",
        "maintenance-worker:",
        "notification-worker:",
        "python -m app.services.notification_worker",
        "stop_grace_period: 30s",
        "no-new-privileges:true",
    ):
        assert required in compose_text

    env_text = (_BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "ENVIRONMENT=",
        "CORS_ALLOWED_ORIGINS=",
        "DATABASE_URL=",
        "JWT_SECRET_KEY=",
        "RAZORPAY_KEY_ID=",
        "RAZORPAY_KEY_SECRET=",
        "RAZORPAY_WEBHOOK_SECRET=",
        "NOTIFICATION_ENCRYPTION_KEY=",
        "EMAIL_PROVIDER=",
        "EMAIL_FROM_ADDRESS=",
        "SMTP_HOST=",
        "EMAIL_HTTP_ENDPOINT=",
        "PAYMENT_CLOSURE_RECONCILIATION_PROBE_SCHEDULE_MINUTES=",
    ):
        assert key in env_text


def test_logging_sensitive_filter_redacts_notification_and_auth_secrets():
    filt = SensitiveDataFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="event",
        args=(),
        exc_info=None,
    )
    record.notification_encryption_key = "fernet-secret"
    record.encrypted_secret_payload = "cipher-secret"
    record.smtp_password = "smtp-password"
    record.email_http_api_key = "http-api-key"
    record.reset_token = "raw-reset-token"
    record.verification_token = "raw-verify-token"

    assert filt.filter(record) is True
    assert record.notification_encryption_key == "[REDACTED]"
    assert record.encrypted_secret_payload == "[REDACTED]"
    assert record.smtp_password == "[REDACTED]"
    assert record.email_http_api_key == "[REDACTED]"
    assert record.reset_token == "[REDACTED]"
    assert record.verification_token == "[REDACTED]"

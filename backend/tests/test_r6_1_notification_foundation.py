from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
import time
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.notification_crypto import (
    NotificationEncryptionError,
    decrypt_secret_payload,
    encrypt_secret_payload,
    generate_encryption_key,
)
from app.models.notification_outbox import NotificationOutbox
from app.services.email_provider import (
    ConsoleEmailProvider,
    EmailMessage,
    EmailSendResult,
    HttpEmailProvider,
    InMemoryEmailProvider,
    PermanentEmailError,
    TransientEmailError,
)
from app.services.notification_service import enqueue_notification_in_tx
from app.services.notification_templates import (
    TEMPLATE_REGISTRY,
    UnknownTemplateError,
    render_notification_template,
)
from app.services.notification_worker import (
    calculate_notification_retry_delay,
    process_pending_notifications,
    recover_expired_notification_leases,
    run_notification_worker_loop,
)
from tests.pg_isolation import _BACKEND_DIR, ephemeral_pg_session_factory


class _FlakyProvider:
    """Test provider raising a scripted sequence of errors or succeeding."""

    name = "flaky"

    def __init__(self, outcomes: list[Exception | str]) -> None:
        self._outcomes = list(outcomes)
        self.sent: list[EmailMessage] = []
        self._lock = threading.Lock()

    def send(self, message: EmailMessage) -> EmailSendResult:
        with self._lock:
            outcome = self._outcomes.pop(0) if self._outcomes else "ok"
            if isinstance(outcome, Exception):
                raise outcome
            self.sent.append(message)
            return EmailSendResult(provider=self.name, provider_message_id=f"ok-{len(self.sent)}")


class _SlowCaptureProvider:
    """Test provider simulating slow network calls so concurrent SKIP LOCKED overlap is real."""

    name = "slow"

    def __init__(self, delay_seconds: float = 0.05) -> None:
        self.delay_seconds = delay_seconds
        self.sent: list[EmailMessage] = []
        self._lock = threading.Lock()

    def send(self, message: EmailMessage) -> EmailSendResult:
        time.sleep(self.delay_seconds)
        with self._lock:
            self.sent.append(message)
            return EmailSendResult(provider=self.name, provider_message_id=f"slow-{len(self.sent)}")


# ---------------------------------------------------------------------------
# 1. Encryption & Security
# ---------------------------------------------------------------------------


def test_fernet_roundtrip_and_wrong_key_rejected():
    key_a = generate_encryption_key()
    key_b = generate_encryption_key()
    secret = {"token": "ultra-secret-reset-value-12345"}

    ct = encrypt_secret_payload(secret, encryption_key=key_a)
    assert "ultra-secret-reset-value-12345" not in ct
    assert decrypt_secret_payload(ct, encryption_key=key_a) == secret

    with pytest.raises(NotificationEncryptionError):
        decrypt_secret_payload(ct, encryption_key=key_b)

    with pytest.raises(NotificationEncryptionError):
        encrypt_secret_payload(secret, encryption_key="")


def test_enqueue_rejects_sensitive_keys_in_plaintext_payload(db_session: Session):
    for bad_key in ("token", "reset_token", "password", "api_key", "secret_val"):
        with pytest.raises(ValueError):
            enqueue_notification_in_tx(
                db_session,
                idempotency_key=f"bad-{bad_key}-{uuid.uuid4().hex}",
                event_type="customer.password_reset",
                template_key="customer.password_reset",
                recipient_address="alice@example.com",
                payload={bad_key: "plaintext-oops"},
            )


# ---------------------------------------------------------------------------
# 2. Atomic Transactional Enqueue, Rollback & Idempotency
# ---------------------------------------------------------------------------


def test_enqueue_rolls_back_with_business_transaction_and_deduplicates(db_session: Session):
    idem_rb = f"rb-{uuid.uuid4().hex}"
    enqueue_notification_in_tx(
        db_session,
        idempotency_key=idem_rb,
        event_type="customer.order_placed",
        template_key="customer.order_placed",
        recipient_address="Buyer@Example.com",
        payload={"order_number": "ORD-RB-1", "total_amount": "500.00", "currency": "INR"},
    )
    db_session.rollback()
    assert (
        db_session.query(NotificationOutbox)
        .filter_by(idempotency_key=idem_rb)
        .first()
        is None
    )

    idem = f"dup-{uuid.uuid4().hex}"
    row1, created1 = enqueue_notification_in_tx(
        db_session,
        idempotency_key=idem,
        event_type="customer.order_placed",
        template_key="customer.order_placed",
        recipient_address="Buyer@Example.com",
        payload={"order_number": "ORD-1", "total_amount": "999.50", "currency": "INR"},
    )
    row2, created2 = enqueue_notification_in_tx(
        db_session,
        idempotency_key=idem,
        event_type="customer.order_placed",
        template_key="customer.order_placed",
        recipient_address="Buyer@Example.com",
        payload={"order_number": "ORD-1", "total_amount": "999.50", "currency": "INR"},
    )
    db_session.commit()
    assert created1 is True
    assert created2 is False
    assert row1.id == row2.id
    assert row1.recipient_address == "buyer@example.com"


# ---------------------------------------------------------------------------
# 3. Templates & Providers
# ---------------------------------------------------------------------------


def test_templates_render_and_escape_html():
    # Ensure every non-secret template renders cleanly and escapes HTML injection.
    for key in TEMPLATE_REGISTRY:
        if key in {"customer.email_verification", "customer.password_reset"}:
            rendered = render_notification_template(
                key,
                payload={"first_name": "<script>alert(1)</script>", "expires_at": "2026-12-23T00:00:00Z"},
                secret_payload={"token": "tok_abc+123"},
            )
            assert "tok_abc%2B123" in rendered.html_body
            assert "<script>" not in rendered.html_body
        else:
            rendered = render_notification_template(
                key,
                payload={
                    "order_number": "ORD-<X>",
                    "seller_order_number": "SO-<Y>",
                    "shipment_number": "SHP-<1>",
                    "settlement_number": "SET-<1>",
                    "amount": "100.00",
                    "total_amount": "100.00",
                    "payout_amount": "90.00",
                    "currency": "INR",
                    "title": "<Alert>",
                    "summary": "Check <dashboard>",
                },
            )
            assert rendered.subject
            assert "<script>" not in rendered.html_body
            assert "&lt;" in rendered.html_body

    with pytest.raises(UnknownTemplateError):
        render_notification_template("nonexistent.template")


def test_http_and_console_email_providers(monkeypatch):
    console_res = ConsoleEmailProvider().send(
        EmailMessage(
            to_address="a@example.com",
            subject="Hi",
            text_body="Body",
            html_body="<p>Body</p>",
            from_address="no-reply@example.com",
            from_name="Platform",
            event_type="customer.order_placed",
            idempotency_key="k1",
        )
    )
    assert console_res.provider == "console"

    def _mock_post_503(*_args, **_kwargs):
        return httpx.Response(503, json={"error": "unavailable"})

    def _mock_post_400(*_args, **_kwargs):
        return httpx.Response(400, json={"error": "bad recipient"})

    def _mock_post_200(*_args, **_kwargs):
        return httpx.Response(200, json={"id": "msg_12345"})

    provider = HttpEmailProvider(endpoint="https://email.test/send", api_key="key")

    monkeypatch.setattr(httpx, "post", _mock_post_200)
    ok = provider.send(
        EmailMessage(
            to_address="a@example.com",
            subject="Hi",
            text_body="Body",
            html_body="<p>Body</p>",
            from_address="no-reply@example.com",
            from_name="Platform",
            event_type="customer.order_placed",
            idempotency_key="k2",
        )
    )
    assert ok.provider_message_id == "msg_12345"

    monkeypatch.setattr(httpx, "post", _mock_post_503)
    with pytest.raises(TransientEmailError):
        provider.send(
            EmailMessage(
                to_address="a@example.com",
                subject="Hi",
                text_body="Body",
                html_body="<p>Body</p>",
                from_address="no-reply@example.com",
                from_name="Platform",
                event_type="customer.order_placed",
                idempotency_key="k3",
            )
        )

    monkeypatch.setattr(httpx, "post", _mock_post_400)
    with pytest.raises(PermanentEmailError):
        provider.send(
            EmailMessage(
                to_address="a@example.com",
                subject="Hi",
                text_body="Body",
                html_body="<p>Body</p>",
                from_address="no-reply@example.com",
                from_name="Platform",
                event_type="customer.order_placed",
                idempotency_key="k4",
            )
        )


# ---------------------------------------------------------------------------
# 4. Worker Delivery, Secret Wipe, Backoff Retry, Dead-Letter & Lease Recovery
# ---------------------------------------------------------------------------


def test_worker_sends_encrypted_secret_and_wipes_ciphertext(db_session: Session):
    key = generate_encryption_key()
    raw_secret = "reset-token-secret-xyz987"
    row, _ = enqueue_notification_in_tx(
        db_session,
        idempotency_key=f"pw-{uuid.uuid4().hex}",
        event_type="customer.password_reset",
        template_key="customer.password_reset",
        recipient_address="user@example.com",
        payload={"expires_at": "2026-12-23T00:00:00Z"},
        secret_payload={"token": raw_secret},
        encryption_key=key,
    )
    db_session.commit()
    assert row.encrypted_secret_payload is not None
    assert raw_secret not in row.encrypted_secret_payload
    assert raw_secret not in str(row.payload)

    provider = InMemoryEmailProvider()
    counts = process_pending_notifications(
        db_session,
        provider=provider,
        encryption_key=key,
        lease_renew_interval_seconds=None,
    )
    assert counts["sent"] == 1
    assert len(provider.sent_messages) == 1
    assert raw_secret in provider.sent_messages[0].text_body

    db_session.refresh(row)
    assert row.status == "sent"
    assert row.sent_at is not None
    assert row.encrypted_secret_payload is None


def test_worker_retry_backoff_dead_letter_and_permanent_secret_wipe(db_session: Session):
    assert calculate_notification_retry_delay(1, base_backoff_seconds=30, max_backoff_seconds=300) == 30
    assert calculate_notification_retry_delay(2, base_backoff_seconds=30, max_backoff_seconds=300) == 60
    assert calculate_notification_retry_delay(5, base_backoff_seconds=30, max_backoff_seconds=300) == 300

    key = generate_encryption_key()
    row, _ = enqueue_notification_in_tx(
        db_session,
        idempotency_key=f"retry-{uuid.uuid4().hex}",
        event_type="customer.password_reset",
        template_key="customer.password_reset",
        recipient_address="flaky@example.com",
        payload={"expires_at": "soon"},
        secret_payload={"token": "secret-stays-encrypted-until-terminal"},
        max_attempts=2,
        encryption_key=key,
    )
    db_session.commit()

    # Attempt 1: transient failure -> retry_scheduled, ciphertext preserved for retry.
    flaky = _FlakyProvider([TransientEmailError("503 timeout"), TransientEmailError("503 again")])
    c1 = process_pending_notifications(
        db_session,
        provider=flaky,
        encryption_key=key,
        lease_renew_interval_seconds=None,
    )
    assert c1["retry_scheduled"] == 1
    db_session.refresh(row)
    assert row.status == "retry_scheduled"
    assert row.attempt_count == 1
    assert row.next_retry_at is not None
    assert row.encrypted_secret_payload is not None

    # Force retry due and run attempt 2 -> dead_lettered, ciphertext wiped!
    row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    c2 = process_pending_notifications(
        db_session,
        provider=flaky,
        encryption_key=key,
        lease_renew_interval_seconds=None,
    )
    assert c2["dead_lettered"] == 1
    db_session.refresh(row)
    assert row.status == "dead_lettered"
    assert row.dead_lettered_at is not None
    assert row.encrypted_secret_payload is None


def test_expired_lease_recovery_and_stale_lease_guard(db_session: Session):
    # Expired lease below max_attempts -> retry_scheduled
    r1, _ = enqueue_notification_in_tx(
        db_session,
        idempotency_key=f"lease-rq-{uuid.uuid4().hex}",
        event_type="customer.order_placed",
        template_key="customer.order_placed",
        recipient_address="a@example.com",
        payload={"order_number": "ORD-L1"},
        max_attempts=3,
    )
    r1.status = "processing"
    r1.lease_token = "old-token"
    r1.locked_until = datetime.now(timezone.utc) - timedelta(seconds=10)

    # Expired lease at max_attempts -> dead_lettered & secret wiped
    key = generate_encryption_key()
    r2, _ = enqueue_notification_in_tx(
        db_session,
        idempotency_key=f"lease-dl-{uuid.uuid4().hex}",
        event_type="customer.password_reset",
        template_key="customer.password_reset",
        recipient_address="b@example.com",
        payload={"expires_at": "soon"},
        secret_payload={"token": "must-wipe"},
        max_attempts=1,
        encryption_key=key,
    )
    r2.status = "processing"
    r2.lease_token = "old-token-2"
    r2.locked_until = datetime.now(timezone.utc) - timedelta(seconds=10)
    db_session.commit()

    rec = recover_expired_notification_leases(db_session)
    assert rec == {"requeued": 1, "dead_lettered": 1}

    db_session.refresh(r1)
    db_session.refresh(r2)
    assert r1.status == "retry_scheduled"
    assert r1.lease_token is None
    assert r2.status == "dead_lettered"
    assert r2.encrypted_secret_payload is None


def test_graceful_shutdown_loop():
    stop_event = threading.Event()
    stop_event.set()
    run_notification_worker_loop(
        stop_event=stop_event,
        poll_interval_seconds=0.1,
        batch_size=10,
    )


# ---------------------------------------------------------------------------
# 5. Real PostgreSQL SKIP LOCKED Concurrency & Migration Safety
# ---------------------------------------------------------------------------


def test_postgres_skip_locked_concurrent_workers_and_migration():
    with ephemeral_pg_session_factory() as (pg_engine, pg_factory):
        with pg_factory() as seed:
            for i in range(6):
                enqueue_notification_in_tx(
                    seed,
                    idempotency_key=f"pg-notif-{i}",
                    event_type="customer.order_placed",
                    template_key="customer.order_placed",
                    recipient_address=f"buyer{i}@example.com",
                    payload={"order_number": f"ORD-PG-{i}", "total_amount": "100.00", "currency": "INR"},
                )
            seed.commit()

        # Competing workers with slow provider: each notification MUST be delivered exactly once.
        provider = _SlowCaptureProvider(delay_seconds=0.05)

        def _run_worker(idx: int):
            with pg_factory() as s:
                return process_pending_notifications(
                    s,
                    batch_size=3,
                    provider=provider,
                    worker_id=f"pg-worker-{idx}",
                    lease_renew_interval_seconds=None,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_run_worker, range(2)))

        total_sent = sum(r["sent"] for r in results)
        assert total_sent == 6, results
        sent_keys = [m.idempotency_key for m in provider.sent]
        assert len(sent_keys) == 6
        assert len(set(sent_keys)) == 6

        # DB-level CHECK constraint rejects sent row with non-null encrypted_secret_payload.
        with pytest.raises(Exception):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO notification_outbox
                            (id, idempotency_key, event_type, channel, template_key,
                             recipient_address, payload, encrypted_secret_payload, status)
                        VALUES
                            (:id, 'bad-secret', 'customer.password_reset', 'email',
                             'customer.password_reset', 'x@example.com', '{}'::json,
                             'should-fail', 'sent')
                        """
                    ),
                    {"id": uuid.uuid4()},
                )

        # Verify stale lease token cannot finalize another worker's processing row.
        from app.services.notification_worker import _finalize_sent
        with pg_factory() as s:
            r, _ = enqueue_notification_in_tx(
                s,
                idempotency_key="stale-lease-test",
                event_type="customer.order_placed",
                template_key="customer.order_placed",
                recipient_address="s@example.com",
                payload={"order_number": "ORD-STALE"},
            )
            r.status = "processing"
            r.lease_token = "active-worker-token"
            r.locked_until = datetime.now(timezone.utc) + timedelta(minutes=2)
            s.commit()
            target_id = r.id

        with pg_factory() as stale_s:
            assert _finalize_sent(stale_s, target_id, lease_token="stale-worker-token") is False
        with pg_factory() as verify_s:
            assert verify_s.get(NotificationOutbox, target_id).status == "processing"

        # Migration downgrade -> s6b7c8d9e0f1 and re-upgrade -> t7c8d9e0f1a2
        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = pg_engine.url.render_as_string(hide_password=False)
            alembic_cfg = AlembicConfig()
            alembic_cfg.set_main_option("path_separator", "os")
            alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
            alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))

            command.downgrade(alembic_cfg, "s6b7c8d9e0f1")
            command.upgrade(alembic_cfg, "head")
            with pg_engine.connect() as conn:
                assert conn.execute(text("SELECT count(*) FROM notification_outbox")).scalar() == 0
        finally:
            settings.DATABASE_URL = orig_url

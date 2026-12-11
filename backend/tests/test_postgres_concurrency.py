from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.reconciliation_worker import (
    release_reconciliation_lock,
    try_acquire_reconciliation_lock,
)


@pytest.fixture()
def pg_session_factory():
    """Provide a PostgreSQL sessionmaker if a PostgreSQL instance is reachable."""
    db_url = os.getenv("POSTGRES_TEST_DATABASE_URL") or settings.DATABASE_URL
    if not db_url.startswith("postgresql"):
        pytest.skip("PostgreSQL URL not configured")

    pg_engine = create_engine(db_url, connect_args={"connect_timeout": 2})
    try:
        conn = pg_engine.connect()
        conn.close()
    except OperationalError as exc:
        pg_engine.dispose()
        pytest.skip(f"PostgreSQL server not reachable: {exc}")

    factory = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    try:
        yield factory
    finally:
        pg_engine.dispose()


def test_postgres_for_update_skip_locked_webhook_claiming(pg_session_factory):
    now = datetime.now(timezone.utc)
    evt_1_id = f"evt_pg_skip_{uuid.uuid4().hex[:10]}"
    evt_2_id = f"evt_pg_skip_{uuid.uuid4().hex[:10]}"

    setup_db = pg_session_factory()
    try:
        setup_db.add_all(
            [
                PaymentWebhookEvent(
                    event_id=evt_1_id,
                    event_type="order.paid",
                    payload={"event": "order.paid"},
                    status="pending",
                    attempt_count=0,
                    received_at=now - timedelta(seconds=10),
                ),
                PaymentWebhookEvent(
                    event_id=evt_2_id,
                    event_type="order.paid",
                    payload={"event": "order.paid"},
                    status="pending",
                    attempt_count=0,
                    received_at=now - timedelta(seconds=5),
                ),
            ]
        )
        setup_db.commit()

        session_a = pg_session_factory()
        session_b = pg_session_factory()
        try:
            claim_stmt = (
                select(PaymentWebhookEvent)
                .where(
                    PaymentWebhookEvent.event_id.in_([evt_1_id, evt_2_id]),
                    PaymentWebhookEvent.status == "pending",
                )
                .order_by(PaymentWebhookEvent.received_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )

            # Session A locks evt_1 without committing yet.
            claimed_a = session_a.execute(claim_stmt).scalar_one()
            assert claimed_a.event_id == evt_1_id

            # Session B skips locked evt_1 and claims evt_2.
            claimed_b = session_b.execute(claim_stmt).scalar_one()
            assert claimed_b.event_id == evt_2_id

            claimed_a.status = "processed"
            session_a.commit()

            claimed_b.status = "processed"
            session_b.commit()

            # Neither event is claimable once both sessions commit.
            verify_db = pg_session_factory()
            try:
                remaining = verify_db.execute(claim_stmt).scalar_one_or_none()
                assert remaining is None
            finally:
                verify_db.close()
        finally:
            session_a.close()
            session_b.close()
    finally:
        setup_db.execute(
            delete(PaymentWebhookEvent).where(
                PaymentWebhookEvent.event_id.in_([evt_1_id, evt_2_id])
            )
        )
        setup_db.commit()
        setup_db.close()


def test_postgres_advisory_lock_prevents_concurrent_reconciliation(pg_session_factory):
    test_lock_id = 748291034599887766
    session_a = pg_session_factory()
    session_b = pg_session_factory()

    acquired_a = False
    acquired_b_after = False
    try:
        acquired_a = try_acquire_reconciliation_lock(session_a, lock_id=test_lock_id)
        assert acquired_a is True

        # While Session A holds the advisory lock, Session B must fail to acquire it.
        acquired_b_while_held = try_acquire_reconciliation_lock(
            session_b, lock_id=test_lock_id
        )
        assert acquired_b_while_held is False

        release_reconciliation_lock(session_a, lock_id=test_lock_id)
        acquired_a = False

        # Once Session A releases the lock, Session B can acquire it.
        acquired_b_after = try_acquire_reconciliation_lock(
            session_b, lock_id=test_lock_id
        )
        assert acquired_b_after is True
    finally:
        if acquired_a:
            release_reconciliation_lock(session_a, lock_id=test_lock_id)
        if acquired_b_after:
            release_reconciliation_lock(session_b, lock_id=test_lock_id)
        session_a.close()
        session_b.close()

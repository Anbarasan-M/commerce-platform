from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Callable

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.database.database import SessionLocal
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.payment_webhook_service import process_razorpay_webhook_event

logger = logging.getLogger(__name__)


def renew_webhook_lease(
    db: Session,
    event_pk,
    *,
    lock_ttl_seconds: int = 300,
) -> datetime | None:
    """Extend locked_until for an active processing webhook event."""
    new_expiry = datetime.now(timezone.utc) + timedelta(seconds=lock_ttl_seconds)
    result = db.execute(
        update(PaymentWebhookEvent)
        .where(
            PaymentWebhookEvent.id == event_pk,
            PaymentWebhookEvent.status == "processing",
        )
        .values(locked_until=new_expiry)
    )
    db.commit()
    return new_expiry if result.rowcount else None


def _start_lease_heartbeat(
    event_pk,
    *,
    lock_ttl_seconds: int,
    renew_interval_seconds: float,
    session_factory: Callable[[], Session],
) -> tuple[threading.Event, threading.Thread]:
    """Start a background heartbeat thread that renews an event's lease."""
    stop_event = threading.Event()

    def _heartbeat_loop():
        while not stop_event.wait(renew_interval_seconds):
            hb_db = session_factory()
            try:
                renewed = renew_webhook_lease(
                    hb_db,
                    event_pk,
                    lock_ttl_seconds=lock_ttl_seconds,
                )
                if renewed is None:
                    break
            except Exception:
                logger.exception(
                    "Failed to renew webhook lease for event %s",
                    event_pk,
                )
                hb_db.rollback()
            finally:
                hb_db.close()

    thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    thread.start()
    return stop_event, thread


def process_pending_webhook_events(
    db: Session,
    *,
    batch_size: int = 20,
    max_attempts: int = 5,
    lock_ttl_seconds: int = 300,
    base_backoff_seconds: int = 60,
    lease_renew_interval_seconds: float | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> dict:
    """Claim and process due pending/retryable Razorpay webhook events."""
    now = datetime.now(timezone.utc)

    # Transition expired processing leases that already exhausted max_attempts
    # to a terminal failed state so they do not stay stuck in processing.
    exhausted_expired = (
        db.execute(
            select(PaymentWebhookEvent)
            .where(
                PaymentWebhookEvent.status == "processing",
                PaymentWebhookEvent.attempt_count >= max_attempts,
                PaymentWebhookEvent.locked_until.is_not(None),
                PaymentWebhookEvent.locked_until <= now,
            )
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    if exhausted_expired:
        for expired_event in exhausted_expired:
            expired_event.status = "failed"
            expired_event.locked_until = None
            expired_event.next_retry_at = None
            if not expired_event.processing_error:
                expired_event.processing_error = (
                    "Processing lease expired after maximum attempts"
                )
        db.commit()

    due_condition = or_(
        PaymentWebhookEvent.status == "pending",
        and_(
            PaymentWebhookEvent.status == "processing",
            PaymentWebhookEvent.attempt_count < max_attempts,
            PaymentWebhookEvent.locked_until.is_not(None),
            PaymentWebhookEvent.locked_until <= now,
        ),
        and_(
            PaymentWebhookEvent.status == "failed",
            PaymentWebhookEvent.attempt_count < max_attempts,
            or_(
                PaymentWebhookEvent.next_retry_at.is_(None),
                PaymentWebhookEvent.next_retry_at <= now,
            ),
        ),
    )
    lock_condition = or_(
        PaymentWebhookEvent.locked_until.is_(None),
        PaymentWebhookEvent.locked_until <= now,
    )

    claimed_events = (
        db.execute(
            select(PaymentWebhookEvent)
            .where(due_condition, lock_condition)
            .order_by(PaymentWebhookEvent.received_at.asc())
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )

    if not claimed_events:
        return {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}

    claimed_ids = []
    lock_expiry = now + timedelta(seconds=lock_ttl_seconds)
    for event in claimed_events:
        event.status = "processing"
        event.locked_until = lock_expiry
        claimed_ids.append(event.id)

    db.commit()

    counts = {"claimed": len(claimed_ids), "processed": 0, "ignored": 0, "failed": 0}

    for event_pk in claimed_ids:
        # Refresh the lease right before starting each event so earlier items
        # in the batch do not eat into this event's processing lease.
        renew_webhook_lease(db, event_pk, lock_ttl_seconds=lock_ttl_seconds)

        event = db.get(PaymentWebhookEvent, event_pk)
        if not event:
            continue

        hb_stop = None
        hb_thread = None
        if lease_renew_interval_seconds and lease_renew_interval_seconds > 0:
            hb_factory = session_factory or (
                SessionLocal
                if db.get_bind().dialect.name == "postgresql"
                else None
            )
            if hb_factory is not None:
                hb_stop, hb_thread = _start_lease_heartbeat(
                    event_pk,
                    lock_ttl_seconds=lock_ttl_seconds,
                    renew_interval_seconds=lease_renew_interval_seconds,
                    session_factory=hb_factory,
                )

        try:
            result = process_razorpay_webhook_event(
                db=db,
                event_id=event.event_id,
                payload=event.payload,
            )
            if hb_stop is not None:
                hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)

            final_status = result.get("status", "processed")
            if final_status not in {"processed", "ignored"}:
                final_status = "processed"

            event.status = final_status
            event.processed_at = datetime.now(timezone.utc)
            event.locked_until = None
            event.processing_error = None
            event.next_retry_at = None
            db.commit()

            counts[final_status] += 1

        except Exception as exc:
            if hb_stop is not None:
                hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)

            logger.exception(
                "Failed to process webhook event %s (%s)",
                event.event_id,
                event.id,
            )
            db.rollback()

            failed_event = db.get(PaymentWebhookEvent, event_pk)
            if failed_event:
                fail_now = datetime.now(timezone.utc)
                failed_event.attempt_count += 1
                failed_event.status = "failed"
                failed_event.processing_error = str(exc)
                failed_event.locked_until = None
                if failed_event.attempt_count < max_attempts:
                    backoff = base_backoff_seconds * (
                        2 ** (failed_event.attempt_count - 1)
                    )
                    failed_event.next_retry_at = fail_now + timedelta(
                        seconds=backoff
                    )
                else:
                    failed_event.next_retry_at = None
                db.commit()

            counts["failed"] += 1

    return counts

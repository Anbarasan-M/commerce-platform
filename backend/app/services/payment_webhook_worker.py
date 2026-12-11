from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.payment_webhook_service import process_razorpay_webhook_event

logger = logging.getLogger(__name__)


def process_pending_webhook_events(
    db: Session,
    *,
    batch_size: int = 20,
    max_attempts: int = 5,
    lock_ttl_seconds: int = 300,
    base_backoff_seconds: int = 60,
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
        event = db.get(PaymentWebhookEvent, event_pk)
        if not event:
            continue

        try:
            result = process_razorpay_webhook_event(
                db=db,
                event_id=event.event_id,
                payload=event.payload,
            )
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

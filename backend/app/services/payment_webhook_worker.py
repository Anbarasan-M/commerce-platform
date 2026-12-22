import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import threading
from typing import Callable, Sequence
import uuid
import signal
from app.core.config import settings
from app.core.logging import configure_logging

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.logging import correlation_scope
from app.core.metrics import (
    webhook_batch_duration_seconds,
    worker_execution_failures_total,
)
from app.database.database import SessionLocal
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.health_service import record_worker_heartbeat
from app.services.job_monitoring_service import (
    finish_job_run,
    record_worker_poll_heartbeat,
    start_job_run,
)
from app.services.payment_service import (
    PaymentCaptureConflictError,
    record_payment_capture_conflict,
)
from app.services.payment_webhook_service import process_razorpay_webhook_event
from app.services.reconciliation_log_service import create_reconciliation_log

logger = logging.getLogger(__name__)


def renew_webhook_lease(
    db: Session,
    event_pk,
    *,
    lock_ttl_seconds: int = 300,
    lease_token: str | None = None,
) -> datetime | None:
    """Extend locked_until for an active processing webhook event."""
    new_expiry = datetime.now(timezone.utc) + timedelta(seconds=lock_ttl_seconds)
    conditions = [
        PaymentWebhookEvent.id == event_pk,
        PaymentWebhookEvent.status == "processing",
    ]
    if lease_token is not None:
        conditions.append(PaymentWebhookEvent.lease_token == lease_token)

    result = db.execute(
        update(PaymentWebhookEvent)
        .where(*conditions)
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
    lease_token: str,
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
                    lease_token=lease_token,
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


def recover_expired_webhook_leases(
    db: Session,
    *,
    max_attempts: int = 5,
) -> dict:
    """Recover expired processing leases from crashed workers.

    Events below max_attempts are returned to pending (clearing locked_until
    and lease_token) so they become eligible for retry; events at or above
    max_attempts are transitioned to terminal failed.
    """
    now = datetime.now(timezone.utc)
    expired_events = (
        db.execute(
            select(PaymentWebhookEvent)
            .where(
                PaymentWebhookEvent.status == "processing",
                PaymentWebhookEvent.locked_until.is_not(None),
                PaymentWebhookEvent.locked_until <= now,
            )
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )

    recovered = 0
    exhausted = 0
    for event in expired_events:
        event.locked_until = None
        event.lease_token = None
        if event.attempt_count >= max_attempts:
            event.status = "failed"
            event.next_retry_at = None
            if not event.processing_error:
                event.processing_error = (
                    "Processing lease expired after maximum attempts"
                )
            exhausted += 1
        else:
            event.status = "pending"
            recovered += 1

    if expired_events:
        db.commit()

    return {"recovered": recovered, "exhausted": exhausted}


def calculate_retry_delay_seconds(
    attempt_number: int,
    *,
    base_backoff_seconds: int = 60,
    max_backoff_seconds: int = 3600,
) -> int:
    """Compute bounded exponential backoff delay in seconds for a retry attempt."""
    if attempt_number <= 0:
        raise ValueError("attempt_number must be positive")
    if base_backoff_seconds <= 0:
        raise ValueError("base_backoff_seconds must be positive")
    if max_backoff_seconds <= 0:
        raise ValueError("max_backoff_seconds must be positive")

    delay = base_backoff_seconds * (2 ** (attempt_number - 1))
    return min(delay, max_backoff_seconds)


def process_pending_webhook_events(
    db: Session,
    *,
    batch_size: int = 20,
    max_attempts: int = 5,
    lock_ttl_seconds: int = 300,
    base_backoff_seconds: int = 60,
    max_backoff_seconds: int = 3600,
    lease_renew_interval_seconds: float | None = None,
    session_factory: Callable[[], Session] | None = None,
    worker_id: str | None = None,
    stop_event: threading.Event | None = None,
) -> dict:
    """Claim and process due pending/retryable Razorpay webhook events."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    if lock_ttl_seconds <= 0:
        raise ValueError("lock_ttl_seconds must be positive")
    if base_backoff_seconds <= 0:
        raise ValueError("base_backoff_seconds must be positive")
    if max_backoff_seconds <= 0:
        raise ValueError("max_backoff_seconds must be positive")

    if stop_event is not None and stop_event.is_set():
        return {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}

    now = datetime.now(timezone.utc)
    lease_token = worker_id or f"worker-{uuid.uuid4().hex}"

    # Recover crashed-worker leases before claiming new events.
    recover_expired_webhook_leases(db, max_attempts=max_attempts)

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
        record_worker_heartbeat("webhook_worker", healthy=True, details={"claimed": 0})
        record_worker_poll_heartbeat(
            db,
            job_name="webhook_worker",
            worker_id=lease_token,
            summary={"claimed": 0, "processed": 0, "ignored": 0, "failed": 0},
        )
        return {"claimed": 0, "processed": 0, "ignored": 0, "failed": 0}

    claimed_ids = []
    lock_expiry = now + timedelta(seconds=lock_ttl_seconds)
    for event in claimed_events:
        event.status = "processing"
        event.locked_until = lock_expiry
        event.lease_token = lease_token
        claimed_ids.append(event.id)

    db.commit()

    run_id, run_started_at = start_job_run(
        db,
        job_name="webhook_worker",
        worker_id=lease_token,
        correlation_id=f"wh-batch-{uuid.uuid4().hex[:12]}",
        lease_ttl_seconds=lock_ttl_seconds,
    )

    counts = {"claimed": len(claimed_ids), "processed": 0, "ignored": 0, "failed": 0}
    batch_start = datetime.now(timezone.utc)
    logger.info(
        "Claimed %d webhook events",
        len(claimed_ids),
        extra={"lease_token": lease_token, "claimed": len(claimed_ids)},
    )

    for idx, event_pk in enumerate(claimed_ids):
        if stop_event is not None and stop_event.is_set():
            remaining_ids = claimed_ids[idx:]
            if remaining_ids:
                db.execute(
                    update(PaymentWebhookEvent)
                    .where(
                        PaymentWebhookEvent.id.in_(remaining_ids),
                        PaymentWebhookEvent.status == "processing",
                        PaymentWebhookEvent.lease_token == lease_token,
                    )
                    .values(
                        status="pending",
                        locked_until=None,
                        lease_token=None,
                    )
                )
                db.commit()
                logger.info(
                    "Graceful shutdown: released %d unstarted webhook events",
                    len(remaining_ids),
                )
            break

        # Refresh the lease right before starting each event so earlier items
        # in the batch do not eat into this event's processing lease.
        renewed = renew_webhook_lease(
            db,
            event_pk,
            lock_ttl_seconds=lock_ttl_seconds,
            lease_token=lease_token,
        )
        if renewed is None:
            continue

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
                    lease_token=lease_token,
                )

        try:
            with correlation_scope(f"wh-{event.event_id}"):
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

            # Only finalize if this worker still owns the lease.
            updated = db.execute(
                update(PaymentWebhookEvent)
                .where(
                    PaymentWebhookEvent.id == event_pk,
                    PaymentWebhookEvent.status == "processing",
                    PaymentWebhookEvent.lease_token == lease_token,
                )
                .values(
                    status=final_status,
                    processed_at=datetime.now(timezone.utc),
                    locked_until=None,
                    lease_token=None,
                    processing_error=None,
                    next_retry_at=None,
                )
            )
            if updated.rowcount == 0:
                logger.warning(
                    "Lost lease ownership for webhook event %s (%s); rolling back",
                    event.event_id,
                    event_pk,
                )
                db.rollback()
                continue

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
            if (
                failed_event
                and failed_event.status == "processing"
                and failed_event.lease_token == lease_token
            ):
                cur_attempts = failed_event.attempt_count
                is_capture_conflict = isinstance(exc, PaymentCaptureConflictError)
                if is_capture_conflict:
                    # Close read snapshot so conflict persistence runs in a clean fresh transaction.
                    db.rollback()
                    try:
                        record_payment_capture_conflict(
                            db,
                            payment_id=exc.payment_id,
                            gateway_payment_id=exc.gateway_payment_id or "",
                            captured_amount=(
                                exc.captured_amount
                                if exc.captured_amount is not None
                                else Decimal("0.00")
                            ),
                            currency=exc.currency or "",
                            provider=exc.provider,
                            provider_order_id=exc.provider_order_id,
                            gateway_response=exc.gateway_response,
                            detected_via=exc.detected_via,
                            commit=False,
                        )
                        create_reconciliation_log(
                            db=db,
                            entity_type="payment",
                            entity_id=exc.payment_id,
                            provider=exc.provider,
                            previous_status=exc.previous_status,
                            gateway_status=exc.gateway_status,
                            resulting_status=exc.previous_status,
                            result="mismatch",
                            error=str(exc),
                        )
                        terminal_attempts = max(cur_attempts + 1, max_attempts)
                        updated = db.execute(
                            update(PaymentWebhookEvent)
                            .where(
                                PaymentWebhookEvent.id == event_pk,
                                PaymentWebhookEvent.status == "processing",
                                PaymentWebhookEvent.lease_token == lease_token,
                            )
                            .values(
                                attempt_count=terminal_attempts,
                                status="failed",
                                processing_error=str(exc),
                                locked_until=None,
                                lease_token=None,
                                next_retry_at=None,
                            )
                        )
                        if updated.rowcount == 0:
                            db.rollback()
                        else:
                            db.commit()
                            logger.error(
                                "Webhook event %s (%s) recorded capture conflict and stopped automatic retries",
                                failed_event.event_id,
                                event_pk,
                            )
                    except Exception as conflict_exc:
                        logger.exception(
                            "Failed to persist capture conflict for webhook event %s (%s); scheduling recoverable retry",
                            event.event_id,
                            event_pk,
                        )
                        db.rollback()
                        fail_now = datetime.now(timezone.utc)
                        next_attempts = cur_attempts + 1
                        if next_attempts < max_attempts:
                            backoff = calculate_retry_delay_seconds(
                                next_attempts,
                                base_backoff_seconds=base_backoff_seconds,
                                max_backoff_seconds=max_backoff_seconds,
                            )
                            next_retry = fail_now + timedelta(seconds=backoff)
                        else:
                            next_retry = None
                        db.execute(
                            update(PaymentWebhookEvent)
                            .where(
                                PaymentWebhookEvent.id == event_pk,
                                PaymentWebhookEvent.status == "processing",
                                PaymentWebhookEvent.lease_token == lease_token,
                            )
                            .values(
                                attempt_count=next_attempts,
                                status="failed",
                                processing_error=(
                                    f"Conflict persistence failed ({conflict_exc}); "
                                    f"original error: {exc}"
                                ),
                                locked_until=None,
                                lease_token=None,
                                next_retry_at=next_retry,
                            )
                        )
                        db.commit()
                else:
                    fail_now = datetime.now(timezone.utc)
                    next_attempts = cur_attempts + 1
                    if next_attempts < max_attempts:
                        backoff = calculate_retry_delay_seconds(
                            next_attempts,
                            base_backoff_seconds=base_backoff_seconds,
                            max_backoff_seconds=max_backoff_seconds,
                        )
                        next_retry = fail_now + timedelta(seconds=backoff)
                        logger.warning(
                            "Webhook event %s (%s) failed on attempt %d/%d; scheduling retry in %ds",
                            failed_event.event_id,
                            event_pk,
                            next_attempts,
                            max_attempts,
                            backoff,
                        )
                    else:
                        next_retry = None
                        logger.error(
                            "Webhook event %s (%s) reached terminal failure after %d/%d attempts",
                            failed_event.event_id,
                            event_pk,
                            next_attempts,
                            max_attempts,
                        )

                    db.execute(
                        update(PaymentWebhookEvent)
                        .where(
                            PaymentWebhookEvent.id == event_pk,
                            PaymentWebhookEvent.status == "processing",
                            PaymentWebhookEvent.lease_token == lease_token,
                        )
                        .values(
                            attempt_count=next_attempts,
                            status="failed",
                            processing_error=str(exc),
                            locked_until=None,
                            lease_token=None,
                            next_retry_at=next_retry,
                        )
                    )
                    db.commit()

            counts["failed"] += 1

    duration_ms = round(
        (datetime.now(timezone.utc) - batch_start).total_seconds() * 1000,
        2,
    )
    logger.info(
        "Completed webhook batch",
        extra={
            "lease_token": lease_token,
            "duration_ms": duration_ms,
            **counts,
        },
    )
    record_worker_heartbeat(
        "webhook_worker",
        healthy=True,
        details={"duration_ms": duration_ms, **counts},
    )
    run_status = (
        "failed"
        if counts["failed"] > 0 and counts["processed"] == 0 and counts["ignored"] == 0
        else "succeeded"
    )
    webhook_batch_duration_seconds.observe(duration_ms / 1000.0)
    if run_status == "failed":
        worker_execution_failures_total.inc(job_name="webhook_worker")
    finish_job_run(
        db,
        run_id,
        status=run_status,
        started_at=run_started_at,
        summary=counts,
        error_message=(
            f"{counts['failed']} webhook event(s) failed in batch"
            if counts["failed"] > 0
            else None
        ),
    )
    return counts


def run_webhook_worker_loop(
    *,
    stop_event: threading.Event,
    poll_interval_seconds: float = 5.0,
    batch_size: int = 20,
    max_attempts: int = 5,
    lock_ttl_seconds: int = 300,
    base_backoff_seconds: int = 60,
    max_backoff_seconds: int = 3600,
    lease_renew_interval_seconds: float | None = 60.0,
    session_factory: Callable[[], Session] = SessionLocal,
    worker_id: str | None = None,
) -> None:
    """Continuously process pending webhooks until stop_event is set."""
    while not stop_event.is_set():
        db = session_factory()
        try:
            process_pending_webhook_events(
                db,
                batch_size=batch_size,
                max_attempts=max_attempts,
                lock_ttl_seconds=lock_ttl_seconds,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                lease_renew_interval_seconds=lease_renew_interval_seconds,
                session_factory=session_factory,
                worker_id=worker_id,
                stop_event=stop_event,
            )
        except Exception:
            logger.exception("Webhook worker loop iteration failed")
            db.rollback()
        finally:
            db.close()

        if stop_event.wait(poll_interval_seconds):
            break


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dedicated background worker for processing Razorpay webhook events.",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=settings.WEBHOOK_WORKER_POLL_INTERVAL_SECONDS,
        help="Polling interval in seconds between webhook queue checks.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=settings.WEBHOOK_WORKER_BATCH_SIZE,
        help="Maximum number of webhook events claimed per batch.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process a single batch of pending webhook events and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if args.batch_size <= 0:
        raise ValueError("batch_size must be positive")

    if args.once:
        db = SessionLocal()
        try:
            process_pending_webhook_events(db, batch_size=args.batch_size)
        finally:
            db.close()
        return 0

    stop_event = threading.Event()

    def handle_shutdown(signum, frame):
        logger.info("Webhook worker shutdown signal received: %s", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    logger.info(
        "Starting payment webhook worker (interval=%ss, batch_size=%s)",
        args.poll_interval_seconds,
        args.batch_size,
    )

    try:
        run_webhook_worker_loop(
            stop_event=stop_event,
            poll_interval_seconds=args.poll_interval_seconds,
            batch_size=args.batch_size,
        )
    finally:
        logger.info("Payment webhook worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
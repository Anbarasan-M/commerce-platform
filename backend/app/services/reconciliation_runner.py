from datetime import datetime, timedelta, timezone
import logging
import signal
import threading
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.database import SessionLocal
from app.models.payment import Payment
from app.models.refund import Refund
from app.services.payment_reconciliation_service import reconcile_payment
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.refund_reconciliation_service import reconcile_refund

logger = logging.getLogger(__name__)

DEFAULT_PAYMENT_STALE_MINUTES = 15
DEFAULT_REFUND_STALE_MINUTES = 30
DEFAULT_PAYMENT_BATCH_SIZE = 100
DEFAULT_REFUND_BATCH_SIZE = 100
DEFAULT_RECONCILIATION_INTERVAL_SECONDS = 300

ELIGIBLE_PAYMENT_STATUSES = ("pending", "initiated", "authorized")
ELIGIBLE_REFUND_STATUSES = ("processing", "pending")


def get_stale_payment_candidates(
    db: Session,
    *,
    stale_minutes: int = DEFAULT_PAYMENT_STALE_MINUTES,
    batch_size: int = DEFAULT_PAYMENT_BATCH_SIZE,
) -> list[tuple]:
    """Return (payment_id, status) pairs for stale unresolved Razorpay payments."""
    if batch_size <= 0:
        raise ValueError("payment_batch_size must be greater than 0")
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
    return db.execute(
        select(Payment.id, Payment.status)
        .where(
            Payment.provider == "razorpay",
            Payment.status.in_(ELIGIBLE_PAYMENT_STATUSES),
            Payment.provider_order_id.is_not(None),
            Payment.updated_at <= cutoff,
        )
        .order_by(Payment.updated_at.asc(), Payment.id.asc())
        .limit(batch_size)
    ).all()


def get_stale_refund_candidates(
    db: Session,
    *,
    stale_minutes: int = DEFAULT_REFUND_STALE_MINUTES,
    batch_size: int = DEFAULT_REFUND_BATCH_SIZE,
) -> list[tuple]:
    """Return (refund_id, status) pairs for stale unresolved Razorpay refunds."""
    if batch_size <= 0:
        raise ValueError("refund_batch_size must be greater than 0")
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
    return db.execute(
        select(Refund.id, Refund.status)
        .where(
            Refund.provider == "razorpay",
            Refund.status.in_(ELIGIBLE_REFUND_STATUSES),
            Refund.provider_refund_id.is_not(None),
            Refund.updated_at <= cutoff,
        )
        .order_by(Refund.updated_at.asc(), Refund.id.asc())
        .limit(batch_size)
    ).all()


def _run_entity_batch(
    db: Session,
    *,
    entity_type: str,
    candidates: list[tuple],
    reconcile_fn: Callable,
) -> dict:
    """Reconcile each candidate in its own transaction with failure isolation."""
    summary = {
        "checked": len(candidates),
        "reconciled": 0,
        "unchanged": 0,
        "mismatch": 0,
        "failed": 0,
    }

    for entity_id, previous_status in candidates:
        try:
            outcome = reconcile_fn(db, entity_id)
            db.commit()

            result = outcome.get("result")
            if result == "reconciled":
                summary["reconciled"] += 1
            elif result == "unchanged":
                summary["unchanged"] += 1
            elif result == "mismatch":
                summary["mismatch"] += 1
            else:
                summary["unchanged"] += 1

        except Exception as exc:
            logger.exception(
                "Reconciliation failed for %s %s",
                entity_type,
                entity_id,
            )
            db.rollback()

            try:
                create_reconciliation_log(
                    db=db,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    provider="razorpay",
                    previous_status=previous_status,
                    gateway_status=None,
                    resulting_status=previous_status,
                    result="failed",
                    error=str(exc),
                )
                db.commit()
            except Exception:
                logger.exception(
                    "Failed to persist reconciliation error log for %s %s",
                    entity_type,
                    entity_id,
                )
                db.rollback()

            summary["failed"] += 1

    return summary


def run_reconciliation(
    db: Session,
    *,
    payment_stale_minutes: int = DEFAULT_PAYMENT_STALE_MINUTES,
    refund_stale_minutes: int = DEFAULT_REFUND_STALE_MINUTES,
    payment_batch_size: int = DEFAULT_PAYMENT_BATCH_SIZE,
    refund_batch_size: int = DEFAULT_REFUND_BATCH_SIZE,
) -> dict:
    """Select stale payment and refund candidates and reconcile them in batches."""
    payment_candidates = get_stale_payment_candidates(
        db,
        stale_minutes=payment_stale_minutes,
        batch_size=payment_batch_size,
    )
    payment_summary = _run_entity_batch(
        db,
        entity_type="payment",
        candidates=payment_candidates,
        reconcile_fn=reconcile_payment,
    )

    refund_candidates = get_stale_refund_candidates(
        db,
        stale_minutes=refund_stale_minutes,
        batch_size=refund_batch_size,
    )
    refund_summary = _run_entity_batch(
        db,
        entity_type="refund",
        candidates=refund_candidates,
        reconcile_fn=reconcile_refund,
    )

    return {
        "payments": payment_summary,
        "refunds": refund_summary,
    }


def run_reconciliation_job() -> dict:
    """Execute one scheduled reconciliation cycle using a fresh DB session."""
    db = SessionLocal()
    try:
        return run_reconciliation(db)
    finally:
        db.close()


def run_reconciliation_scheduler_loop(
    *,
    stop_event: threading.Event,
    interval_seconds: float = DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
    job_fn: Callable[[], dict] = run_reconciliation_job,
    run_immediately: bool = False,
) -> None:
    """Run reconciliation periodically in a standalone process until stopped."""
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")

    if run_immediately and not stop_event.is_set():
        try:
            job_fn()
        except Exception:
            logger.exception("Scheduled reconciliation run failed")

    while not stop_event.is_set():
        if stop_event.wait(interval_seconds):
            break
        try:
            job_fn()
        except Exception:
            logger.exception("Scheduled reconciliation run failed")


def main() -> None:
    """CLI entrypoint for running the standalone reconciliation scheduler."""
    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    run_reconciliation_scheduler_loop(stop_event=stop_event)


if __name__ == "__main__":
    main()

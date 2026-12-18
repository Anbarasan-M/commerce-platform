from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Callable

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.database.database import SessionLocal
from app.models.order import Order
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
    """
    Return (refund_id, status) pairs for stale unresolved Razorpay refunds.

    Includes:
      - pending/processing refunds with a stored provider_refund_id
      - marketplace processing refunds whose provider_refund_id is NULL (e.g. submit timeout)
        when parent Payment has provider_payment_id for exact receipt-based recovery.
    """
    if batch_size <= 0:
        raise ValueError("refund_batch_size must be greater than 0")
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
    return db.execute(
        select(Refund.id, Refund.status)
        .join(Payment, Payment.id == Refund.payment_id)
        .join(Order, Order.id == Payment.order_id)
        .where(
            Refund.provider == "razorpay",
            Refund.updated_at <= cutoff,
            or_(
                and_(
                    Refund.status.in_(ELIGIBLE_REFUND_STATUSES),
                    Refund.provider_refund_id.is_not(None),
                ),
                and_(
                    Order.business_id.is_(None),
                    Refund.status == "processing",
                    Refund.provider_refund_id.is_(None),
                    Refund.is_orphaned_capture_refund.is_(False),
                    Payment.provider_payment_id.is_not(None),
                ),
            ),
        )
        .order_by(Refund.updated_at.asc(), Refund.id.asc())
        .limit(batch_size)
    ).all()


def _empty_batch_summary() -> dict:
    return {
        "checked": 0,
        "reconciled": 0,
        "unchanged": 0,
        "mismatch": 0,
        "failed": 0,
    }


def _run_entity_batch(
    db: Session,
    *,
    entity_type: str,
    candidates: list[tuple],
    reconcile_fn: Callable,
    stop_event: threading.Event | None = None,
) -> dict:
    """Reconcile each candidate in its own transaction with failure isolation."""
    summary = _empty_batch_summary()

    for entity_id, previous_status in candidates:
        if stop_event is not None and stop_event.is_set():
            logger.info(
                "Graceful shutdown: stopping %s reconciliation batch after %d/%d items",
                entity_type,
                summary["checked"],
                len(candidates),
            )
            break

        summary["checked"] += 1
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
    stop_event: threading.Event | None = None,
) -> dict:
    """Select stale payment and refund candidates and reconcile them in batches."""
    if stop_event is not None and stop_event.is_set():
        return {
            "payments": _empty_batch_summary(),
            "refunds": _empty_batch_summary(),
        }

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
        stop_event=stop_event,
    )

    if stop_event is not None and stop_event.is_set():
        return {
            "payments": payment_summary,
            "refunds": _empty_batch_summary(),
        }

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
        stop_event=stop_event,
    )

    summary = {
        "payments": payment_summary,
        "refunds": refund_summary,
    }
    logger.info(
        "Reconciliation batch completed",
        extra={
            "payments_checked": payment_summary["checked"],
            "payments_reconciled": payment_summary["reconciled"],
            "payments_mismatch": payment_summary["mismatch"],
            "payments_failed": payment_summary["failed"],
            "refunds_checked": refund_summary["checked"],
            "refunds_reconciled": refund_summary["reconciled"],
            "refunds_mismatch": refund_summary["mismatch"],
            "refunds_failed": refund_summary["failed"],
        },
    )
    return summary


def run_reconciliation_job() -> dict:
    """Execute one scheduled reconciliation cycle using a fresh DB session."""
    db = SessionLocal()
    try:
        return run_reconciliation(db)
    finally:
        db.close()

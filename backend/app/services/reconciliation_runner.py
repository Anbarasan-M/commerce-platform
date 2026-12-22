from datetime import datetime, timedelta, timezone
import inspect
import logging
import threading
from typing import Callable, Sequence

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.database import SessionLocal
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.payment_recovery_window import PaymentRecoveryWindow
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.services.order_payment_service import _normalize_utc
from app.services.payment_reconciliation_service import (
    reconcile_payment,
    resolve_closure_probe_schedule,
)
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.refund_reconciliation_service import reconcile_refund

logger = logging.getLogger(__name__)

DEFAULT_PAYMENT_STALE_MINUTES = 15
DEFAULT_REFUND_STALE_MINUTES = 30
DEFAULT_PAYMENT_BATCH_SIZE = 100
DEFAULT_REFUND_BATCH_SIZE = 100
DEFAULT_RECONCILIATION_INTERVAL_SECONDS = 300
DEFAULT_FAILED_PAYMENT_LOOKBACK_HOURS = 48
DEFAULT_FAILED_PAYMENT_BATCH_LIMIT = 20

ELIGIBLE_PAYMENT_STATUSES = ("pending", "initiated", "authorized")
ELIGIBLE_REFUND_STATUSES = ("processing", "pending")


def _select_balanced_failed_candidates(
    gateway_candidates: list[tuple],
    closure_candidates: list[tuple],
    limit: int,
) -> list[tuple]:
    """
    Allocate failed-payment budget fairly between single-probe gateway failures
    and bounded expiry/cancellation recovery candidates while using unused slots.
    """
    if limit <= 0:
        return []

    gw_quota = (limit + 1) // 2
    cl_quota = limit // 2
    gw_head = list(gateway_candidates[:gw_quota])
    cl_head = list(closure_candidates[:cl_quota])

    spare = limit - len(gw_head) - len(cl_head)
    gw_tail = list(gateway_candidates[len(gw_head):])
    cl_tail = list(closure_candidates[len(cl_head):])

    if spare > 0 and gw_tail:
        take = gw_tail[:spare]
        gw_head.extend(take)
        spare -= len(take)
    if spare > 0 and cl_tail:
        take = cl_tail[:spare]
        cl_head.extend(take)

    # Interleave so neither pool starves when a batch stops early.
    combined: list[tuple] = []
    max_len = max(len(gw_head), len(cl_head)) if (gw_head or cl_head) else 0
    for idx in range(max_len):
        if idx < len(gw_head):
            combined.append(gw_head[idx])
        if idx < len(cl_head):
            combined.append(cl_head[idx])
    return combined


def get_stale_payment_candidates(
    db: Session,
    *,
    stale_minutes: int = DEFAULT_PAYMENT_STALE_MINUTES,
    batch_size: int = DEFAULT_PAYMENT_BATCH_SIZE,
    include_failed_conflicts: bool = True,
    failed_lookback_hours: int = DEFAULT_FAILED_PAYMENT_LOOKBACK_HOURS,
    failed_batch_limit: int = DEFAULT_FAILED_PAYMENT_BATCH_LIMIT,
    closure_window_hours: int | None = None,
    closure_max_attempts: int | None = None,
    closure_probe_schedule_minutes: Sequence[int] | None = None,
    closure_min_cooldown_minutes: int | None = None,
    now: datetime | None = None,
) -> list[tuple]:
    """
    Return (payment_id, status) pairs for stale unresolved Razorpay payments.

    Candidate priority and fairness:
      1. Active pre-capture payments ('pending', 'initiated', 'authorized') fill up to
         batch_size first so live checkouts are never starved.
      2. Within any remaining budget capped by failed_batch_limit, single-probe gateway
         failures and locally closed expiry/cancellation payments share slots fairly:
         - Gateway failures: probed at most once within failed_lookback_hours.
         - Closure recovery window: probed across a distributed multi-checkpoint backoff
           schedule (default [15m, 1h, 3h, 6h, 12h, 24h, 36h, 47h]) spanning 48 hours
           with catch-up cooldown protection, tracked durably via PaymentRecoveryWindow
           and ReconciliationLog.
    """
    if batch_size <= 0:
        raise ValueError("payment_batch_size must be greater than 0")

    eff_window_hours, eff_schedule, eff_min_cooldown = resolve_closure_probe_schedule(
        window_hours=closure_window_hours,
        max_attempts=closure_max_attempts,
        probe_schedule_minutes=closure_probe_schedule_minutes,
        min_cooldown_minutes=closure_min_cooldown_minutes,
        stale_minutes=stale_minutes,
    )

    current_now = _normalize_utc(now or datetime.now(timezone.utc))
    cutoff = current_now - timedelta(minutes=stale_minutes)
    active_candidates = db.execute(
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

    remaining = batch_size - len(active_candidates)
    if not include_failed_conflicts or remaining <= 0 or failed_batch_limit <= 0:
        return active_candidates

    failed_budget = min(remaining, failed_batch_limit)
    existing_conflict_exists = exists(
        select(PaymentCaptureConflict.id).where(
            PaymentCaptureConflict.payment_id == Payment.id
        )
    )

    gateway_failed_candidates: list[tuple] = []
    if failed_lookback_hours > 0:
        lookback_cutoff = current_now - timedelta(hours=failed_lookback_hours)
        has_closure_window_exists = exists(
            select(PaymentRecoveryWindow.id).where(
                PaymentRecoveryWindow.payment_id == Payment.id
            )
        )
        already_probed_exists = exists(
            select(ReconciliationLog.id).where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == Payment.id,
                ReconciliationLog.created_at >= Payment.updated_at,
                ReconciliationLog.outcome.in_(("unchanged", "mismatch", "reconciled")),
            )
        )
        gateway_failed_candidates = db.execute(
            select(Payment.id, Payment.status)
            .where(
                Payment.provider == "razorpay",
                Payment.status == "failed",
                Payment.provider_order_id.is_not(None),
                ~has_closure_window_exists,
                Payment.updated_at <= cutoff,
                Payment.updated_at >= lookback_cutoff,
                ~existing_conflict_exists,
                ~already_probed_exists,
            )
            .order_by(Payment.updated_at.asc(), Payment.id.asc())
            .limit(failed_budget)
        ).all()

    closure_candidates: list[tuple] = []
    if eff_window_hours > 0 and eff_schedule:
        closure_window_cutoff = current_now - timedelta(hours=eff_window_hours)

        terminal_closure_log_exists = exists(
            select(ReconciliationLog.id).where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == Payment.id,
                ReconciliationLog.created_at >= PaymentRecoveryWindow.closed_at,
                ReconciliationLog.outcome.in_(("mismatch", "reconciled")),
            )
        )
        probe_count_sq = (
            select(func.count(ReconciliationLog.id))
            .where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == Payment.id,
                ReconciliationLog.created_at >= PaymentRecoveryWindow.closed_at,
            )
            .correlate(Payment, PaymentRecoveryWindow)
            .scalar_subquery()
        )
        last_probe_sq = (
            select(func.max(ReconciliationLog.created_at))
            .where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == Payment.id,
                ReconciliationLog.created_at >= PaymentRecoveryWindow.closed_at,
            )
            .correlate(Payment, PaymentRecoveryWindow)
            .scalar_subquery()
        )

        # Evaluate each scheduled checkpoint offset relative to current_now and closed_at.
        offset_due_expr = case(
            *(
                (
                    probe_count_sq == idx,
                    PaymentRecoveryWindow.closed_at
                    <= (
                        current_now
                        - timedelta(
                            minutes=(
                                max(offset_min, stale_minutes)
                                if idx == 0
                                else offset_min
                            )
                        )
                    ),
                )
                for idx, offset_min in enumerate(eff_schedule)
            ),
            else_=False,
        )

        # Prevent back-to-back catch-up bursts after temporary worker downtime while
        # preserving exact spacing on every scheduled checkpoint under normal cadence.
        cooldown_whens = [
            (probe_count_sq == 0, True),
            *(
                (
                    probe_count_sq == idx,
                    or_(
                        last_probe_sq.is_(None),
                        last_probe_sq
                        <= (
                            current_now
                            - timedelta(
                                minutes=min(
                                    eff_min_cooldown,
                                    eff_schedule[idx] - eff_schedule[idx - 1],
                                )
                            )
                        ),
                    ),
                )
                for idx in range(1, len(eff_schedule))
            ),
        ]
        cooldown_due_expr = case(*cooldown_whens, else_=False)

        closure_candidates = db.execute(
            select(Payment.id, Payment.status)
            .join(PaymentRecoveryWindow, PaymentRecoveryWindow.payment_id == Payment.id)
            .join(Order, Order.id == Payment.order_id)
            .where(
                Payment.provider == "razorpay",
                Payment.status == "failed",
                Payment.provider_order_id.is_not(None),
                Order.status == "cancelled",
                Order.payment_status == "unpaid",
                PaymentRecoveryWindow.closed_at >= closure_window_cutoff,
                ~existing_conflict_exists,
                ~terminal_closure_log_exists,
                probe_count_sq < len(eff_schedule),
                offset_due_expr,
                cooldown_due_expr,
            )
            .order_by(
                func.coalesce(last_probe_sq, PaymentRecoveryWindow.closed_at).asc(),
                PaymentRecoveryWindow.closed_at.asc(),
                Payment.id.asc(),
            )
            .limit(failed_budget)
        ).all()

    selected_failed = _select_balanced_failed_candidates(
        gateway_failed_candidates,
        closure_candidates,
        failed_budget,
    )
    return [*active_candidates, *selected_failed]


def get_stale_refund_candidates(
    db: Session,
    *,
    stale_minutes: int = DEFAULT_REFUND_STALE_MINUTES,
    batch_size: int = DEFAULT_REFUND_BATCH_SIZE,
) -> list[tuple]:
    """
    Return (refund_id, status) pairs for stale unresolved Razorpay refunds.

    Includes:
      - pending/processing refunds with a stored provider_refund_id (including orphaned refunds)
      - marketplace or orphaned processing refunds whose provider_refund_id is NULL
        when exact gateway payment attribution exists for receipt-based recovery.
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
                    or_(
                        and_(
                            Refund.is_orphaned_capture_refund.is_(False),
                            Payment.provider_payment_id.is_not(None),
                        ),
                        and_(
                            Refund.is_orphaned_capture_refund.is_(True),
                            Refund.provider_payment_id.is_not(None),
                        ),
                    ),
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
    now: datetime | None = None,
    reconcile_kwargs: dict | None = None,
) -> dict:
    """Reconcile each candidate in its own transaction with failure isolation."""
    summary = _empty_batch_summary()
    accepted_params = inspect.signature(reconcile_fn).parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in accepted_params.values()
    )
    forwarded_kw = {
        k: v
        for k, v in (reconcile_kwargs or {}).items()
        if v is not None and (accepts_var_kw or k in accepted_params)
    }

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
            outcome = reconcile_fn(db, entity_id, **forwarded_kw)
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
                    created_at=now,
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
    closure_window_hours: int | None = None,
    closure_max_attempts: int | None = None,
    closure_probe_schedule_minutes: Sequence[int] | None = None,
    closure_min_cooldown_minutes: int | None = None,
    now: datetime | None = None,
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
        closure_window_hours=closure_window_hours,
        closure_max_attempts=closure_max_attempts,
        closure_probe_schedule_minutes=closure_probe_schedule_minutes,
        closure_min_cooldown_minutes=closure_min_cooldown_minutes,
        now=now,
    )
    payment_summary = _run_entity_batch(
        db,
        entity_type="payment",
        candidates=payment_candidates,
        reconcile_fn=reconcile_payment,
        stop_event=stop_event,
        now=now,
        reconcile_kwargs={
            "now": now,
            "stale_minutes": payment_stale_minutes,
            "closure_window_hours": closure_window_hours,
            "closure_max_attempts": closure_max_attempts,
            "closure_probe_schedule_minutes": closure_probe_schedule_minutes,
            "closure_min_cooldown_minutes": closure_min_cooldown_minutes,
        },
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

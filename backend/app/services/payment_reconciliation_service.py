from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.payment_recovery_window import PaymentRecoveryWindow
from app.models.reconciliation_log import ReconciliationLog
from app.models.seller_order import SellerOrder

from app.services.order_payment_service import _normalize_utc
from app.services.payment_gateway import (
    fetch_razorpay_order_payments,
    fetch_razorpay_payment,
)
from app.services.payment_service import (
    finalize_captured_payment,
    handle_failed_payment,
    record_payment_capture_conflict_locked,
)
from app.services.reconciliation_log_service import (
    create_reconciliation_log,
)

DEFAULT_CLOSURE_STALE_MINUTES = 15


def resolve_closure_probe_schedule(
    *,
    window_hours: int | None = None,
    max_attempts: int | None = None,
    probe_schedule_minutes: Sequence[int] | None = None,
    min_cooldown_minutes: int | None = None,
    stale_minutes: int = DEFAULT_CLOSURE_STALE_MINUTES,
) -> tuple[int, tuple[int, ...], int]:
    """
    Resolve and validate the bounded retry schedule for order-expired/cancelled payments.

    Returns (window_hours, effective_schedule_offsets_minutes, min_cooldown_minutes).
    """
    eff_window_hours = (
        settings.PAYMENT_CLOSURE_RECONCILIATION_WINDOW_HOURS
        if window_hours is None
        else window_hours
    )
    raw_schedule = list(
        settings.PAYMENT_CLOSURE_RECONCILIATION_PROBE_SCHEDULE_MINUTES
        if probe_schedule_minutes is None
        else probe_schedule_minutes
    )
    if probe_schedule_minutes is not None and max_attempts is None:
        eff_max_attempts = len(raw_schedule)
    else:
        eff_max_attempts = (
            settings.PAYMENT_CLOSURE_RECONCILIATION_MAX_ATTEMPTS
            if max_attempts is None
            else max_attempts
        )
    eff_min_cooldown = (
        settings.PAYMENT_CLOSURE_RECONCILIATION_MIN_COOLDOWN_MINUTES
        if min_cooldown_minutes is None
        else min_cooldown_minutes
    )

    if eff_window_hours < 0:
        raise ValueError("closure_window_hours must be non-negative")
    if eff_max_attempts < 0:
        raise ValueError("closure_max_attempts must be non-negative")
    if eff_min_cooldown < 0:
        raise ValueError("closure_min_cooldown_minutes must be non-negative")

    if eff_window_hours == 0 or eff_max_attempts == 0 or not raw_schedule:
        return eff_window_hours, (), eff_min_cooldown

    max_window_minutes = eff_window_hours * 60
    prev_offset = -1
    for offset in raw_schedule:
        if offset < 0:
            raise ValueError("closure_probe_schedule_minutes offsets must be non-negative")
        if offset < prev_offset:
            raise ValueError("closure_probe_schedule_minutes offsets must be non-decreasing")
        if offset > max_window_minutes:
            raise ValueError(
                f"closure probe offset {offset}m exceeds recovery window {max_window_minutes}m"
            )
        prev_offset = offset

    effective_schedule = tuple(raw_schedule[:eff_max_attempts])
    if not effective_schedule:
        return eff_window_hours, (), eff_min_cooldown

    return eff_window_hours, effective_schedule, eff_min_cooldown


def is_closure_probe_due(
    *,
    closed_at: datetime,
    probe_count: int,
    last_probe_at: datetime | None,
    now: datetime,
    window_hours: int,
    schedule_minutes: Sequence[int],
    min_cooldown_minutes: int,
    stale_minutes: int = DEFAULT_CLOSURE_STALE_MINUTES,
) -> bool:
    """
    Evaluate deterministically whether a closure-window payment is currently due for its
    next scheduled probe, preventing outage catch-up bursts and exceeding window bounds.
    """
    if window_hours <= 0 or not schedule_minutes or probe_count >= len(schedule_minutes):
        return False

    closed_ts = _normalize_utc(closed_at)
    now_ts = _normalize_utc(now)
    if closed_ts < now_ts - timedelta(hours=window_hours):
        return False

    first_offset = max(schedule_minutes[0], stale_minutes)
    target_offset = first_offset if probe_count == 0 else schedule_minutes[probe_count]
    if now_ts < closed_ts + timedelta(minutes=target_offset):
        return False

    if probe_count > 0 and last_probe_at is not None:
        step_gap = schedule_minutes[probe_count] - schedule_minutes[probe_count - 1]
        eff_cooldown = min(min_cooldown_minutes, step_gap)
        if _normalize_utc(last_probe_at) > now_ts - timedelta(minutes=eff_cooldown):
            return False

    return True


def _load_locked_closure_probe_state(
    db: Session,
    *,
    payment_id,
) -> tuple[PaymentRecoveryWindow | None, int, datetime | None, bool, bool]:
    """
    Inspect durable closure-window and ReconciliationLog state under the caller's
    Order -> SellerOrder -> Payment FOR UPDATE lock.
    """
    window = db.execute(
        select(PaymentRecoveryWindow).where(
            PaymentRecoveryWindow.payment_id == payment_id
        )
    ).scalar_one_or_none()
    if window is None:
        return None, 0, None, False, False

    probe_count, last_probe_at = db.execute(
        select(
            func.count(ReconciliationLog.id),
            func.max(ReconciliationLog.created_at),
        ).where(
            ReconciliationLog.entity_type == "payment",
            ReconciliationLog.entity_id == payment_id,
            ReconciliationLog.created_at >= window.closed_at,
        )
    ).one()

    terminal_log_exists = (
        db.execute(
            select(ReconciliationLog.id)
            .where(
                ReconciliationLog.entity_type == "payment",
                ReconciliationLog.entity_id == payment_id,
                ReconciliationLog.created_at >= window.closed_at,
                ReconciliationLog.outcome.in_(("mismatch", "reconciled")),
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )

    conflict_exists = (
        db.execute(
            select(PaymentCaptureConflict.id)
            .where(PaymentCaptureConflict.payment_id == payment_id)
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )
    return window, int(probe_count or 0), last_probe_at, terminal_log_exists, conflict_exists


def reconcile_payment(
    db: Session,
    payment_id,
    *,
    now: datetime | None = None,
    stale_minutes: int = DEFAULT_CLOSURE_STALE_MINUTES,
    closure_window_hours: int | None = None,
    closure_max_attempts: int | None = None,
    closure_probe_schedule_minutes: Sequence[int] | None = None,
    closure_min_cooldown_minutes: int | None = None,
) -> dict:
    """
    Reconcile one local payment against Razorpay without holding DB locks across gateway calls.

    Phase 1: Read payment identifiers without locks and close read snapshot.
    Phase 2: Fetch authoritative gateway payment state outside DB locks.
    Phase 3: Lock Order -> SellerOrders (id ASC) -> Payment (FOR UPDATE + populate_existing),
             revalidate all identifiers/amounts/status, and apply idempotent state transition.
    """
    # ------------------------------------------------------------------
    # Phase 1: Lock-free scalar read
    # ------------------------------------------------------------------
    payment_hint = db.execute(
        select(
            Payment.id,
            Payment.order_id,
            Payment.provider,
            Payment.provider_order_id,
            Payment.provider_payment_id,
            Payment.amount,
            Payment.currency,
            Payment.status,
        ).where(Payment.id == payment_id)
    ).one_or_none()

    if payment_hint is None:
        raise ValueError("Payment not found")

    if payment_hint.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if not payment_hint.provider_order_id:
        raise ValueError("Razorpay order ID missing")

    hint_order_id = payment_hint.order_id
    hint_status = payment_hint.status
    hint_provider_order_id = payment_hint.provider_order_id
    hint_provider_payment_id = payment_hint.provider_payment_id
    hint_amount_paise = int(
        (Decimal(str(payment_hint.amount)) * Decimal("100")).quantize(Decimal("1"))
    )
    hint_currency = payment_hint.currency

    # Close read transaction before external Razorpay network I/O.
    db.rollback()

    # ------------------------------------------------------------------
    # Phase 2: External Razorpay API calls outside DB locks
    # ------------------------------------------------------------------
    gateway_payment: dict | None = None
    allow_sibling_capture_pid = False
    multiple_captured_count = 0
    no_capture_gateway_status = "not_captured"

    if hint_status == "failed":
        gateway_payments: list[dict] = []
        if hint_provider_payment_id:
            direct_payment = fetch_razorpay_payment(hint_provider_payment_id)
            if direct_payment.get("status") == "captured":
                gateway_payment = direct_payment
            else:
                no_capture_gateway_status = str(
                    direct_payment.get("status") or "failed"
                )
                allow_sibling_capture_pid = True
                gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
                gateway_payments = gateway_response.get("items", []) or []
        else:
            allow_sibling_capture_pid = True
            gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
            gateway_payments = gateway_response.get("items", []) or []

        if gateway_payment is None:
            captured_candidates = [
                item for item in gateway_payments if item.get("status") == "captured"
            ]
            if len(captured_candidates) > 1:
                multiple_captured_count = len(captured_candidates)
            elif len(captured_candidates) == 1:
                gateway_payment = captured_candidates[0]
            else:
                if not hint_provider_payment_id and gateway_payments:
                    no_capture_gateway_status = str(
                        gateway_payments[0].get("status") or "not_captured"
                    )
    else:
        if hint_provider_payment_id:
            gateway_payment = fetch_razorpay_payment(hint_provider_payment_id)
        else:
            gateway_response = fetch_razorpay_order_payments(hint_provider_order_id)
            gateway_payments = gateway_response.get("items", [])

            matching_payments = [
                item
                for item in gateway_payments
                if item.get("amount") == hint_amount_paise
                and item.get("currency") == hint_currency
            ]

            if len(matching_payments) != 1:
                return {
                    "result": "unchanged",
                    "message": "Unable to uniquely identify gateway payment",
                    "payment_id": str(payment_id),
                    "matches": len(matching_payments),
                }

            gateway_payment = matching_payments[0]

    gateway_payment_id: str | None = None
    if gateway_payment is not None:
        if gateway_payment.get("order_id") != hint_provider_order_id:
            raise ValueError("Razorpay order ID mismatch")

        if gateway_payment.get("amount") != hint_amount_paise:
            raise ValueError("Payment amount mismatch")

        if gateway_payment.get("currency") != hint_currency:
            raise ValueError("Payment currency mismatch")

        gateway_payment_id = gateway_payment.get("id")
        if not gateway_payment_id:
            raise ValueError("Gateway payment ID missing")

        if (
            not allow_sibling_capture_pid
            and hint_provider_payment_id
            and hint_provider_payment_id != gateway_payment_id
        ):
            raise ValueError("Razorpay payment ID mismatch")

    # ------------------------------------------------------------------
    # Phase 3: Reacquire canonical locks and revalidate live DB state
    # ------------------------------------------------------------------
    order = db.execute(
        select(Order)
        .where(Order.id == hint_order_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if order is None:
        raise ValueError("Associated order not found")

    seller_orders = (
        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )

    payment = db.execute(
        select(Payment)
        .where(Payment.id == payment_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()

    if payment is None:
        raise ValueError("Payment not found")

    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.provider_order_id != hint_provider_order_id:
        raise ValueError("Razorpay order ID mismatch")

    if multiple_captured_count > 1:
        closure_window, _, _, terminal_exists, conflict_exists = (
            _load_locked_closure_probe_state(db, payment_id=payment.id)
        )
        if closure_window is not None and (terminal_exists or conflict_exists):
            return {
                "result": "mismatch",
                "skipped_duplicate": True,
                "message": "Multiple captured gateway payments already recorded; manual resolution required",
                "payment_id": str(payment.id),
                "captured_count": multiple_captured_count,
                "local_status": payment.status,
                "gateway_status": "multiple_captured",
                "reconciliation_required": True,
            }

        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=payment.status,
            gateway_status="multiple_captured",
            resulting_status=payment.status,
            result="mismatch",
            error=(
                f"Detected {multiple_captured_count} captured gateway payments on "
                f"order {payment.provider_order_id}; manual resolution required"
            ),
            created_at=now,
        )
        db.flush()
        return {
            "result": "mismatch",
            "message": "Multiple captured gateway payments detected; manual resolution required",
            "payment_id": str(payment.id),
            "captured_count": multiple_captured_count,
            "local_status": payment.status,
            "gateway_status": "multiple_captured",
            "reconciliation_required": True,
        }

    if gateway_payment is None:
        closure_window, probe_count, last_probe_at, terminal_exists, conflict_exists = (
            _load_locked_closure_probe_state(db, payment_id=payment.id)
        )
        if closure_window is not None and payment.status == "failed":
            eff_win_h, eff_sched, eff_cool = resolve_closure_probe_schedule(
                window_hours=closure_window_hours,
                max_attempts=closure_max_attempts,
                probe_schedule_minutes=closure_probe_schedule_minutes,
                min_cooldown_minutes=closure_min_cooldown_minutes,
                stale_minutes=stale_minutes,
            )
            eff_now = _normalize_utc(now or datetime.now(timezone.utc))
            still_due = (
                not terminal_exists
                and not conflict_exists
                and order.status == "cancelled"
                and order.payment_status == "unpaid"
                and is_closure_probe_due(
                    closed_at=closure_window.closed_at,
                    probe_count=probe_count,
                    last_probe_at=last_probe_at,
                    now=eff_now,
                    window_hours=eff_win_h,
                    schedule_minutes=eff_sched,
                    min_cooldown_minutes=eff_cool,
                    stale_minutes=stale_minutes,
                )
            )
            if not still_due:
                return {
                    "result": "unchanged",
                    "skipped_duplicate": True,
                    "message": "Closure recovery probe already satisfied for current schedule window",
                    "payment_id": str(payment.id),
                    "status": payment.status,
                }

        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=payment.status,
            gateway_status=no_capture_gateway_status,
            resulting_status=payment.status,
            result="unchanged",
            created_at=now,
        )
        db.flush()
        return {
            "result": "unchanged",
            "message": "Payment already reconciled",
            "payment_id": str(payment.id),
            "status": payment.status,
        }

    locked_amount_paise = int(
        (Decimal(str(payment.amount)) * Decimal("100")).quantize(Decimal("1"))
    )
    if gateway_payment.get("amount") != locked_amount_paise:
        raise ValueError("Payment amount mismatch")

    if gateway_payment.get("currency") != payment.currency:
        raise ValueError("Payment currency mismatch")

    if (
        not allow_sibling_capture_pid
        and payment.provider_payment_id
        and payment.provider_payment_id != gateway_payment_id
    ):
        raise ValueError("Razorpay payment ID mismatch")

    gateway_status = gateway_payment.get("status")
    previous_status = payment.status

    # Never overwrite a terminal payment status.
    if payment.status in {
        "captured",
        "partially_refunded",
        "refunded",
        "failed",
    }:
        if (
            (payment.status == "failed" and gateway_status == "failed")
            or (
                payment.status in {"captured", "partially_refunded", "refunded"}
                and gateway_status == "captured"
            )
        ):
            create_reconciliation_log(
                db=db,
                entity_type="payment",
                entity_id=payment.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status=gateway_status,
                resulting_status=payment.status,
                result="unchanged",
                created_at=now,
            )
            return {
                "result": "unchanged",
                "message": "Payment already reconciled",
                "payment_id": str(payment.id),
                "status": payment.status,
            }

        conflict_id_str: str | None = None
        if payment.status == "failed" and gateway_status == "captured":
            closure_window, _, _, terminal_exists, conflict_exists = (
                _load_locked_closure_probe_state(db, payment_id=payment.id)
            )
            already_recorded_conflict = db.execute(
                select(PaymentCaptureConflict)
                .where(
                    PaymentCaptureConflict.payment_id == payment.id,
                    PaymentCaptureConflict.gateway_payment_id == gateway_payment_id,
                )
                .limit(1)
            ).scalar_one_or_none()
            if (
                closure_window is not None
                and already_recorded_conflict is not None
                and (terminal_exists or conflict_exists)
            ):
                return {
                    "result": "mismatch",
                    "skipped_duplicate": True,
                    "message": "Terminal payment status preserved",
                    "payment_id": str(payment.id),
                    "gateway_payment_id": gateway_payment_id,
                    "local_status": payment.status,
                    "gateway_status": gateway_status,
                    "reconciliation_required": True,
                    "conflict_id": str(already_recorded_conflict.id),
                }

            captured_dec = (
                Decimal(str(gateway_payment["amount"])) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            conflict = record_payment_capture_conflict_locked(
                db,
                order=order,
                payment=payment,
                gateway_payment_id=gateway_payment_id,
                captured_amount=captured_dec,
                currency=gateway_payment.get("currency") or payment.currency,
                provider=payment.provider,
                provider_order_id=payment.provider_order_id,
                gateway_response=gateway_payment,
                detected_via="reconciliation",
            )
            conflict_id_str = str(conflict.id)

        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=payment.status,
            result="mismatch",
            created_at=now,
        )
        resp = {
            "result": "mismatch",
            "message": "Terminal payment status preserved",
            "payment_id": str(payment.id),
            "gateway_payment_id": gateway_payment_id,
            "local_status": payment.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }
        if conflict_id_str is not None:
            resp["conflict_id"] = conflict_id_str
        return resp

    if gateway_status == "authorized":
        payment.status = "authorized"
        payment.provider_payment_id = gateway_payment_id
        payment.payment_method = gateway_payment.get("method")
        payment.gateway_response = gateway_payment
        payment.failure_reason = None

    elif gateway_status == "captured":
        finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=gateway_payment_id,
            gateway_payment=gateway_payment,
            gateway_response_payload=gateway_payment,
            detected_via="reconciliation",
        )

    elif gateway_status == "failed":
        handle_failed_payment(
            db,
            order=order,
            payment=payment,
            failure_reason=(
                gateway_payment.get("error_description")
                or gateway_payment.get("error_reason")
                or "Payment failed"
            ),
            gateway_payment_id=gateway_payment_id,
            gateway_response=gateway_payment,
        )

    else:
        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=payment.status,
            result="unchanged",
            created_at=now,
        )
        return {
            "result": "unchanged",
            "message": "Gateway payment is not in a final state",
            "payment_id": str(payment.id),
            "gateway_status": gateway_status,
        }

    create_reconciliation_log(
        db=db,
        entity_type="payment",
        entity_id=payment.id,
        provider="razorpay",
        previous_status=previous_status,
        gateway_status=gateway_status,
        resulting_status=payment.status,
        result="reconciled",
        created_at=now,
    )

    db.flush()

    return {
        "result": "reconciled",
        "message": "Payment reconciled successfully",
        "payment_id": str(payment.id),
        "local_status": payment.status,
        "gateway_status": gateway_status,
    }

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
from typing import Any, Callable
import uuid

import razorpay.errors
import requests
from sqlalchemy import exists, select, func
from sqlalchemy.orm import Session

from app.core.error_handling import ExternalServiceError
from app.core.metrics import refunds_processed_total
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.refund import Refund
from app.models.returns import Return, ReturnItem
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment, ShipmentItem
from app.models.user import User
from app.schemas.refund import RefundCreate

from app.services.business_notifications import (
    notify_refund_completed_in_tx,
    notify_refund_initiated_in_tx,
    notify_seller_refund_processed_in_tx,
)
from app.services.ledger_service import post_seller_order_refund_entries
from app.services.payment_gateway import (
    _extract_gateway_refund_receipt,
    create_razorpay_refund,
    fetch_razorpay_payment,
    fetch_razorpay_payment_refunds,
    fetch_razorpay_refund,
    match_razorpay_refund_by_receipt,
)
from app.services.payment_service import (
    CaptureConflictAlreadyResolvedError,
    CaptureConflictNotFoundError,
    CompetingPaymentError,
    DuplicateGatewayPaymentOwnershipError,
    GatewayPaymentMismatchError,
    GatewayPaymentNotCapturedError,
    RecoveryEligibilityError,
)
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.order_payment_service import (
    recalculate_marketplace_order_refund_status,
    recalculate_order_payment_status,
    recalculate_payment_refund_status,
    recalculate_seller_order_refund_status,
)
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)

logger = logging.getLogger(__name__)


REFUND_SORT_COLUMNS = {
    "created_at": Refund.created_at,
    "updated_at": Refund.updated_at,
    "amount": Refund.amount,
    "status": Refund.status,
    "refund_type": Refund.refund_type,
}


ACTIVE_REFUND_STATUSES = {"pending", "processing"}

REFUNDABLE_PAYMENT_STATUSES = {
    "captured",
    "partially_refunded",
}

MONEY_QUANT = Decimal("0.01")


def generate_refund_number() -> str:
    return f"REF-{uuid.uuid4().hex[:12].upper()}"


def _require_decimal(value: Decimal, field_name: str) -> Decimal:
    if (
        isinstance(value, bool)
        or isinstance(value, float)
        or not isinstance(value, Decimal)
    ):
        raise TypeError(f"{field_name} must be a Decimal, never float")
    return value


def _require_marketplace_admin(actor_user: User | None) -> User:
    if (
        actor_user is None
        or not getattr(actor_user, "is_active", False)
        or "MARKETPLACE_ADMIN" not in actor_user.role_names
    ):
        raise PermissionError(
            "Only active MARKETPLACE_ADMIN can authorize marketplace refunds"
        )
    return actor_user


def resolve_refund_gateway_payment_id(
    *,
    payment: Payment,
    refund: Refund,
) -> str:
    """
    Resolve the gateway payment ID for refund validation, submission, and reconciliation.

    Orphaned capture refunds strictly require exact attribution on refund.provider_payment_id
    (never falling back to the failed Payment's provider_payment_id), whereas ordinary
    refunds enforce strict matching against Payment.provider_payment_id.
    """
    if refund.is_orphaned_capture_refund:
        resolved = (refund.provider_payment_id or "").strip()
        if not resolved:
            raise ValueError("Gateway payment ID is missing")
        return resolved

    if not payment.provider_payment_id:
        raise ValueError("Gateway payment ID is missing")
    if (
        refund.provider_payment_id
        and refund.provider_payment_id != payment.provider_payment_id
    ):
        raise ValueError("Gateway payment does not match internal payment")
    return payment.provider_payment_id


def _lock_refund_hierarchy_with_conflicts(
    db: Session,
    *,
    order_id: uuid.UUID,
    return_id: uuid.UUID | None = None,
    payment_id: uuid.UUID | None = None,
    refund_id: uuid.UUID | None = None,
    business_id: uuid.UUID | None = None,
    lock_capture_conflicts: bool = False,
    conflict_id: uuid.UUID | None = None,
) -> tuple[
    Order | None,
    list[SellerOrder],
    Return | None,
    Payment | None,
    list[PaymentCaptureConflict],
    Refund | None,
]:
    """
    Acquire row locks strictly in canonical hierarchy order with fresh DB reads:
      Order -> SellerOrder (id ASC) -> Return (id ASC) -> Payment (id ASC)
      -> PaymentCaptureConflict (id ASC) -> Refund (id ASC).
    """
    order_stmt = select(Order).where(Order.id == order_id)
    if business_id is not None:
        order_stmt = order_stmt.where(Order.business_id == business_id)
    order = db.execute(
        order_stmt.execution_options(populate_existing=True).with_for_update()
    ).scalar_one_or_none()
    if order is None:
        return None, [], None, None, [], None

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

    locked_return = None
    if return_id is not None:
        ret_stmt = select(Return).where(
            Return.id == return_id,
            Return.order_id == order.id,
        )
        if business_id is not None:
            ret_stmt = ret_stmt.where(Return.business_id == business_id)
        locked_return = db.execute(
            ret_stmt.order_by(Return.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

    locked_payment = None
    if payment_id is not None:
        pay_stmt = select(Payment).where(
            Payment.id == payment_id,
            Payment.order_id == order.id,
        )
        if business_id is not None:
            pay_stmt = pay_stmt.where(Payment.business_id == business_id)
        locked_payment = db.execute(
            pay_stmt.order_by(Payment.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

    locked_conflicts: list[PaymentCaptureConflict] = []
    if (lock_capture_conflicts or conflict_id is not None) and locked_payment is not None:
        conf_stmt = select(PaymentCaptureConflict).where(
            PaymentCaptureConflict.payment_id == locked_payment.id,
            PaymentCaptureConflict.order_id == order.id,
        )
        if conflict_id is not None:
            conf_stmt = conf_stmt.where(PaymentCaptureConflict.id == conflict_id)
        locked_conflicts = (
            db.execute(
                conf_stmt.order_by(PaymentCaptureConflict.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )

    locked_refund = None
    if refund_id is not None:
        ref_stmt = select(Refund).where(
            Refund.id == refund_id,
            Refund.order_id == order.id,
        )
        if locked_payment is not None:
            ref_stmt = ref_stmt.where(Refund.payment_id == locked_payment.id)
        locked_refund = db.execute(
            ref_stmt.order_by(Refund.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

    return (
        order,
        seller_orders,
        locked_return,
        locked_payment,
        locked_conflicts,
        locked_refund,
    )


def _lock_refund_hierarchy(
    db: Session,
    *,
    order_id: uuid.UUID,
    return_id: uuid.UUID | None = None,
    payment_id: uuid.UUID | None = None,
    refund_id: uuid.UUID | None = None,
    business_id: uuid.UUID | None = None,
) -> tuple[Order | None, list[SellerOrder], Return | None, Payment | None, Refund | None]:
    """
    Acquire row locks strictly in canonical hierarchy order with fresh DB reads:
      Order -> SellerOrder (id ASC) -> Return (id ASC) -> Payment (id ASC) -> Refund (id ASC).
    """
    order, seller_orders, locked_return, locked_payment, _, locked_refund = (
        _lock_refund_hierarchy_with_conflicts(
            db,
            order_id=order_id,
            return_id=return_id,
            payment_id=payment_id,
            refund_id=refund_id,
            business_id=business_id,
            lock_capture_conflicts=False,
        )
    )
    return order, seller_orders, locked_return, locked_payment, locked_refund


def _validate_refund_gateway_payload(
    *,
    payment: Payment,
    refund: Refund,
    gateway_payload: dict | None,
    expected_status: str | None = None,
) -> dict | None:
    if gateway_payload is None:
        return None

    gateway_refund_id = gateway_payload.get("id")
    if (
        gateway_refund_id
        and refund.provider_refund_id
        and refund.provider_refund_id != gateway_refund_id
    ):
        raise ValueError("Refund ID mismatch")

    gateway_payment_id = gateway_payload.get("payment_id")
    if refund.is_orphaned_capture_refund:
        expected_gateway_payment_id = resolve_refund_gateway_payment_id(
            payment=payment, refund=refund
        )
        if (
            gateway_payment_id is not None
            and gateway_payment_id != expected_gateway_payment_id
        ):
            raise ValueError("Gateway payment does not match internal payment")
    elif (
        gateway_payment_id is not None
        and payment.provider_payment_id is not None
        and gateway_payment_id != payment.provider_payment_id
    ):
        raise ValueError("Gateway payment does not match internal payment")

    expected_paise = int(
        (Decimal(str(refund.amount)) * Decimal("100")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if "amount" in gateway_payload and int(gateway_payload.get("amount", -1)) != expected_paise:
        raise ValueError("Refund amount mismatch")

    if (
        "currency" in gateway_payload
        and gateway_payload.get("currency") != refund.currency
    ):
        raise ValueError("Refund currency mismatch")

    gw_receipt = _extract_gateway_refund_receipt(gateway_payload)
    if (
        gw_receipt is not None
        and gw_receipt.upper() != refund.refund_number.strip().upper()
    ):
        raise ValueError("Gateway refund receipt mismatch")

    if (
        expected_status is not None
        and "status" in gateway_payload
        and gateway_payload.get("status") != expected_status
    ):
        raise ValueError(f"Expected gateway refund status '{expected_status}'")

    return {
        "id": gateway_refund_id or refund.provider_refund_id,
        "status": gateway_payload.get("status"),
        "amount": gateway_payload.get("amount"),
        "currency": gateway_payload.get("currency"),
        "payment_id": gateway_payment_id,
        "speed_requested": gateway_payload.get("speed_requested"),
        "speed_processed": gateway_payload.get("speed_processed"),
        "acquirer_data": gateway_payload.get("acquirer_data"),
    }


def _recalculate_after_refund_change(
    db: Session,
    *,
    order: Order,
    seller_orders: list[SellerOrder],
    payment: Payment,
    order_payment_recalculator: Callable | None = None,
) -> None:
    db.flush()
    recalculate_payment_refund_status(db, payment)
    if order.business_id is None:
        for so in seller_orders:
            recalculate_seller_order_refund_status(db, so)
        recalculate_marketplace_order_refund_status(db, order, seller_orders)
    recalc_fn = order_payment_recalculator or recalculate_order_payment_status
    recalc_fn(db, order)


def _validate_locked_conflict_associations(
    *,
    order: Order,
    payment: Payment,
    refund: Refund,
    capture_conflicts: list[PaymentCaptureConflict] | None,
) -> PaymentCaptureConflict | None:
    if capture_conflicts is None:
        return None

    expected_pid = (
        resolve_refund_gateway_payment_id(payment=payment, refund=refund)
        if refund.is_orphaned_capture_refund
        else None
    )
    matched: list[PaymentCaptureConflict] = []
    for conflict in capture_conflicts:
        if conflict.payment_id != payment.id or conflict.order_id != order.id:
            raise ValueError("Payment capture conflict does not match refund payment")
        if (
            conflict.recovery_refund_id == refund.id
            and expected_pid is not None
            and conflict.gateway_payment_id != expected_pid
        ):
            raise ValueError(
                "Payment capture conflict gateway payment ID does not match orphaned refund"
            )
        if refund.is_orphaned_capture_refund:
            if conflict.recovery_refund_id == refund.id or conflict.gateway_payment_id == expected_pid:
                matched.append(conflict)

    if not refund.is_orphaned_capture_refund:
        return None

    if len(matched) > 1:
        raise ValueError("Multiple capture conflicts matched orphaned capture refund")
    if not matched:
        raise ValueError("Associated capture conflict not found for orphaned capture refund")

    target = matched[0]
    if target.recovery_refund_id is not None and target.recovery_refund_id != refund.id:
        raise ValueError("Capture conflict is already linked to another refund")
    return target


def finalize_processed_refund(
    db: Session,
    *,
    order: Order,
    seller_orders: list[SellerOrder],
    payment: Payment,
    refund: Refund,
    gateway_payload: dict | None = None,
    order_payment_recalculator: Callable | None = None,
    capture_conflicts: list[PaymentCaptureConflict] | None = None,
) -> bool:
    """
    Canonical idempotent convergence handler for a processed refund, shared across:
      - Synchronous Razorpay submission / verification
      - refund.processed webhook processing
      - Refund reconciliation

    Precondition: caller holds FOR UPDATE locks in canonical order:
      Order -> SellerOrder (id ASC) -> Return (id ASC, if present) -> Payment (id ASC)
      -> PaymentCaptureConflict (id ASC, when applicable) -> Refund (id ASC).

    Returns True if this call transitioned the refund into 'processed'; False on idempotent replay.
    Does not commit or rollback.
    """
    if payment.order_id != order.id or refund.order_id != order.id or refund.payment_id != payment.id:
        raise ValueError("Refund, payment, and order associations do not match")

    matched_conflict = _validate_locked_conflict_associations(
        order=order,
        payment=payment,
        refund=refund,
        capture_conflicts=capture_conflicts,
    )

    if refund.is_orphaned_capture_refund and matched_conflict is not None:
        if matched_conflict.status == "recovered":
            raise ValueError(
                "Cannot finalize orphaned capture refund for an already recovered conflict"
            )
        if matched_conflict.status == "refunded" and matched_conflict.recovery_refund_id != refund.id:
            raise ValueError("Capture conflict has already been refunded by another refund")
        if matched_conflict.status not in {"open", "refunded"}:
            raise ValueError(
                f"Capture conflict cannot be refunded in status '{matched_conflict.status}'"
            )

    seller_order: SellerOrder | None = None
    if refund.seller_order_id is not None:
        seller_order = next(
            (so for so in seller_orders if so.id == refund.seller_order_id), None
        )
        if seller_order is None or seller_order.marketplace_order_id != order.id:
            raise ValueError("Refund SellerOrder does not belong to parent order")

    normalized_response = _validate_refund_gateway_payload(
        payment=payment,
        refund=refund,
        gateway_payload=gateway_payload,
        expected_status="processed" if gateway_payload is not None else None,
    )

    if refund.status == "failed":
        raise ValueError("Cannot mark a failed refund as processed")

    newly_processed = refund.status != "processed"

    if normalized_response is not None:
        if normalized_response.get("id"):
            refund.provider_refund_id = normalized_response["id"]
        if normalized_response.get("speed_requested"):
            refund.speed_requested = normalized_response["speed_requested"]
        if "speed_processed" in normalized_response and normalized_response["speed_processed"] is not None:
            refund.speed_processed = normalized_response["speed_processed"]
        refund.gateway_response = normalized_response

    refund.status = "processed"
    if newly_processed:
        refunds_processed_total.inc()

    if (
        refund.is_orphaned_capture_refund
        and matched_conflict is not None
        and matched_conflict.status == "open"
    ):
        matched_conflict.status = "refunded"
        matched_conflict.recovery_refund_id = refund.id
        matched_conflict.resolved_at = matched_conflict.resolved_at or datetime.now(timezone.utc)
        create_reconciliation_log(
            db=db,
            entity_type="payment_capture_conflict",
            entity_id=matched_conflict.id,
            provider=payment.provider,
            previous_status="open",
            gateway_status="refunded",
            resulting_status="refunded",
            result="reconciled",
            error=None,
        )

    if (
        order.business_id is None
        and not refund.is_orphaned_capture_refund
        and seller_order is not None
    ):
        post_seller_order_refund_entries(
            db,
            refund=refund,
            seller_order=seller_order,
            payment=payment,
        )

    _recalculate_after_refund_change(
        db,
        order=order,
        seller_orders=seller_orders,
        payment=payment,
        order_payment_recalculator=order_payment_recalculator,
    )
    if newly_processed and not refund.is_orphaned_capture_refund:
        notify_refund_completed_in_tx(db, order, refund)
        if seller_order is not None:
            notify_seller_refund_processed_in_tx(db, seller_order, refund)
    return newly_processed


def handle_failed_refund(
    db: Session,
    *,
    order: Order,
    seller_orders: list[SellerOrder],
    payment: Payment,
    refund: Refund,
    gateway_payload: dict | None = None,
    order_payment_recalculator: Callable | None = None,
    capture_conflicts: list[PaymentCaptureConflict] | None = None,
) -> bool:
    """
    Canonical idempotent handler for a definitively failed gateway refund.

    Releases reserved refundable balance without posting any seller ledger entries
    while preserving terminal 'processed' refunds and keeping any open capture
    conflict 'open' for retry or recovery.
    """
    if payment.order_id != order.id or refund.order_id != order.id or refund.payment_id != payment.id:
        raise ValueError("Refund, payment, and order associations do not match")

    matched_conflict = _validate_locked_conflict_associations(
        order=order,
        payment=payment,
        refund=refund,
        capture_conflicts=capture_conflicts,
    )
    if (
        refund.is_orphaned_capture_refund
        and matched_conflict is not None
        and matched_conflict.status == "refunded"
        and matched_conflict.recovery_refund_id == refund.id
    ):
        raise ValueError("Cannot mark refund failed after capture conflict was resolved as refunded")

    normalized_response = _validate_refund_gateway_payload(
        payment=payment,
        refund=refund,
        gateway_payload=gateway_payload,
        expected_status="failed" if gateway_payload is not None else None,
    )

    if refund.status == "processed":
        raise ValueError("Cannot mark a processed refund as failed")

    newly_failed = refund.status != "failed"
    if normalized_response is not None:
        if normalized_response.get("id"):
            refund.provider_refund_id = normalized_response["id"]
        if normalized_response.get("speed_requested"):
            refund.speed_requested = normalized_response["speed_requested"]
        if "speed_processed" in normalized_response and normalized_response["speed_processed"] is not None:
            refund.speed_processed = normalized_response["speed_processed"]
        refund.gateway_response = normalized_response

    refund.status = "failed"
    if (
        refund.is_orphaned_capture_refund
        and matched_conflict is not None
        and matched_conflict.status == "open"
    ):
        if matched_conflict.recovery_refund_id == refund.id:
            matched_conflict.recovery_refund_id = None
        matched_conflict.resolved_at = None

    _recalculate_after_refund_change(
        db,
        order=order,
        seller_orders=seller_orders,
        payment=payment,
        order_payment_recalculator=order_payment_recalculator,
    )
    return newly_failed


def _create_refund_record(
    db: Session,
    payment: Payment,
    refund_data: RefundCreate,
    user_id: uuid.UUID | None = None,
) -> Refund:

    """
    Create a refund record within the caller's transaction.

    The caller must lock the payment row before calling
    this helper to prevent concurrent refund reservations.

    This function does not commit or rollback.
    """
    
    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.status not in REFUNDABLE_PAYMENT_STATUSES:
        raise ValueError(
            "Only captured payments can be refunded"
        )

    if not payment.provider_payment_id:
        raise ValueError("Gateway payment ID is missing")

    # Calculate the amount already refunded or reserved (excluding orphaned capture refunds).
    reserved_amount = db.execute(
        select(
            func.coalesce(
                func.sum(Refund.amount),
                0,
            )
        ).where(
            Refund.payment_id == payment.id,
            Refund.is_orphaned_capture_refund.is_(False),
            Refund.status.in_(
                ACTIVE_REFUND_STATUSES | {"processed"}
            ),
        )
    ).scalar_one()

    reserved_amount = Decimal(str(reserved_amount))

    refundable_balance = (
        Decimal(str(payment.amount)) - reserved_amount
    )

    if refundable_balance <= 0:
        raise ValueError("No refundable balance available")

    refund_amount = (
        refund_data.amount
        if refund_data.amount is not None
        else refundable_balance
    )

    refund_amount = Decimal(str(refund_amount))

    if refund_amount > refundable_balance:
        raise ValueError(
            f"Refund amount exceeds available balance "
            f"of {refundable_balance}"
        )

    refund = Refund(
        payment_id=payment.id,
        order_id=payment.order_id,
        refund_number=generate_refund_number(),
        provider=payment.provider,
        amount=refund_amount,
        currency=payment.currency,
        status="pending",
        reason=refund_data.reason,
        speed_requested=refund_data.speed_requested,
        initiated_by_user_id=user_id,
    )

    db.add(refund)
    db.flush()

    return refund


def initiate_refund(
    db: Session,
    business_id: uuid.UUID,
    payment_id: uuid.UUID,
    user_id: uuid.UUID,
    refund_data: RefundCreate,
) -> Refund:

    try:
        payment_hint = db.execute(
            select(Payment.id, Payment.order_id).where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
        ).one_or_none()
        if not payment_hint:
            raise ValueError("Payment not found")

        order, _, _, payment, _ = _lock_refund_hierarchy(
            db,
            order_id=payment_hint.order_id,
            payment_id=payment_id,
            business_id=business_id,
        )
        if not order or not payment:
            raise ValueError("Payment not found")

        refund = _create_refund_record(
            db=db,
            payment=payment,
            refund_data=refund_data,
            user_id=user_id,
        )

        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise


def _resolve_conflict_for_refund(
    refund: Refund,
    capture_conflicts: list[PaymentCaptureConflict] | None,
) -> PaymentCaptureConflict | None:
    if not capture_conflicts:
        return None
    ref_gp = (refund.provider_payment_id or "").strip()
    for conflict in capture_conflicts:
        if (conflict.gateway_payment_id or "").strip() == ref_gp:
            return conflict
    return capture_conflicts[0]


def _invoke_refund_outbox_hook(
    db: Session,
    *,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None,
    event_kind: str,
    refund: Refund,
    capture_conflicts: list[PaymentCaptureConflict] | None = None,
    error_classification: str | None = None,
) -> None:
    if on_before_commit is None:
        return
    conflict = _resolve_conflict_for_refund(refund, capture_conflicts)
    on_before_commit(
        db,
        {
            "event_kind": event_kind,
            "refund": refund,
            "refund_id": refund.id,
            "refund_status": refund.status,
            "provider": refund.provider,
            "provider_refund_id": refund.provider_refund_id,
            "conflict_id": conflict.id if conflict is not None else None,
            "conflict_status": conflict.status if conflict is not None else None,
            "resolution_notes": (
                conflict.resolution_notes if conflict is not None else None
            ),
            "error_classification": error_classification,
        },
    )


def _dispatch_razorpay_refund_and_converge(
    db: Session,
    *,
    refund_id: uuid.UUID,
    order_id: uuid.UUID,
    return_id: uuid.UUID | None,
    payment_id: uuid.UUID,
    business_id: uuid.UUID | None,
    gateway_payment_id: str,
    expected_currency: str,
    amount_in_paise: int,
    refund_number: str,
    speed_requested: str,
    require_marketplace: bool,
    preserve_processing_on_timeout: bool,
    lock_capture_conflicts: bool = False,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None = None,
) -> Refund:
    """
    Execute Razorpay refund creation strictly OUTSIDE database locks/transactions,
    then reacquire canonical locks with populate_existing=True to persist the outcome.

    Precondition: TX1 has already committed Refund in 'processing' status.
    Ambiguous network/gateway errors preserve 'processing' so reserved balance stays
    protected and create_razorpay_refund is never blindly called twice.
    """
    if db.in_transaction():
        db.rollback()

    try:
        gateway_response = create_razorpay_refund(
            payment_id=gateway_payment_id,
            amount=amount_in_paise,
            refund_number=refund_number,
            speed=speed_requested,
        )
    except razorpay.errors.BadRequestError as exc:
        if not preserve_processing_on_timeout:
            raise
        # Definitive provider 400 rejection before refund creation: mark failed cleanly.
        try:
            order, seller_orders, _, payment, locked_conflicts, refund = (
                _lock_refund_hierarchy_with_conflicts(
                    db,
                    order_id=order_id,
                    return_id=return_id,
                    payment_id=payment_id,
                    refund_id=refund_id,
                    business_id=business_id,
                    lock_capture_conflicts=lock_capture_conflicts,
                )
            )
            if order and payment and refund and refund.status == "processing":
                refund.gateway_response = {"error": str(exc)}
                handle_failed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
                _invoke_refund_outbox_hook(
                    db,
                    on_before_commit=on_before_commit,
                    event_kind="dispatch_bad_request",
                    refund=refund,
                    capture_conflicts=locked_conflicts,
                    error_classification=type(exc).__name__,
                )
                db.commit()
                db.refresh(refund)
                return refund
            if order and payment and refund and refund.status == "processed":
                finalize_processed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
                _invoke_refund_outbox_hook(
                    db,
                    on_before_commit=on_before_commit,
                    event_kind="dispatch_converged",
                    refund=refund,
                    capture_conflicts=locked_conflicts,
                )
                db.commit()
                db.refresh(refund)
                return refund
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise
    except (
        razorpay.errors.GatewayError,
        razorpay.errors.ServerError,
        TimeoutError,
        ConnectionError,
        OSError,
        ExternalServiceError,
        RuntimeError,
        requests.exceptions.RequestException,
        json.JSONDecodeError,
    ) as exc:
        if not preserve_processing_on_timeout:
            raise
        # Ambiguous timeout / network failure: keep 'processing' and reserved balance intact.
        logger.warning(
            "Ambiguous Razorpay timeout/error submitting refund %s; preserving processing state: %s",
            refund_id,
            exc,
        )
        db.rollback()
        if on_before_commit is not None:
            try:
                _, _, _, _, locked_conflicts, refreshed = (
                    _lock_refund_hierarchy_with_conflicts(
                        db,
                        order_id=order_id,
                        return_id=return_id,
                        payment_id=payment_id,
                        refund_id=refund_id,
                        business_id=business_id,
                        lock_capture_conflicts=lock_capture_conflicts,
                    )
                )
                if refreshed is not None:
                    _invoke_refund_outbox_hook(
                        db,
                        on_before_commit=on_before_commit,
                        event_kind="dispatch_timeout",
                        refund=refreshed,
                        capture_conflicts=locked_conflicts,
                        error_classification=type(exc).__name__,
                    )
                    db.commit()
                    db.refresh(refreshed)
                    return refreshed
            except Exception:
                db.rollback()
                raise
        refreshed = db.get(Refund, refund_id)
        if refreshed is not None:
            return refreshed
        raise

    gateway_refund_id = gateway_response.get("id")
    gateway_status = gateway_response.get("status")

    if not gateway_refund_id:
        raise ValueError("Gateway refund ID is missing")

    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Invalid gateway refund status")

    if gateway_response.get("payment_id") != gateway_payment_id:
        raise ValueError("Gateway payment ID mismatch")

    if int(gateway_response.get("amount", -1)) != amount_in_paise:
        raise ValueError("Gateway refund amount mismatch")

    if gateway_response.get("currency") != expected_currency:
        raise ValueError("Gateway refund currency mismatch")

    gw_receipt = _extract_gateway_refund_receipt(gateway_response)
    if gw_receipt is not None and gw_receipt.upper() != refund_number.strip().upper():
        raise ValueError("Gateway refund receipt mismatch")

    try:
        order, seller_orders, _, payment, locked_conflicts, refund = (
            _lock_refund_hierarchy_with_conflicts(
                db,
                order_id=order_id,
                return_id=return_id,
                payment_id=payment_id,
                refund_id=refund_id,
                business_id=business_id,
                lock_capture_conflicts=lock_capture_conflicts,
            )
        )

        if not order:
            raise ValueError("Associated order not found")
        if require_marketplace and order.business_id is not None:
            raise ValueError("Only marketplace refunds are supported here")
        if not payment:
            raise ValueError("Associated payment not found")
        if not refund:
            raise ValueError("Refund not found")

        if (
            refund.provider_refund_id
            and refund.provider_refund_id != gateway_refund_id
        ):
            raise ValueError("Refund ID mismatch")

        refund.provider_refund_id = gateway_refund_id

        # Never overwrite a terminal state established concurrently by a webhook.
        if refund.status == "processed":
            finalize_processed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=None,
                capture_conflicts=locked_conflicts,
            )
        elif refund.status == "failed":
            handle_failed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=None,
                capture_conflicts=locked_conflicts,
            )
        elif gateway_status == "processed":
            finalize_processed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=gateway_response,
                capture_conflicts=locked_conflicts,
            )
        elif gateway_status == "failed":
            handle_failed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=gateway_response,
                capture_conflicts=locked_conflicts,
            )
        else:
            refund.status = (
                "processing"
                if (require_marketplace or lock_capture_conflicts) and gateway_status == "pending"
                else gateway_status
            )
            refund.speed_requested = gateway_response.get(
                "speed_requested",
                refund.speed_requested,
            )
            refund.speed_processed = gateway_response.get("speed_processed")
            refund.gateway_response = {
                "id": gateway_refund_id,
                "status": gateway_status,
                "amount": gateway_response.get("amount"),
                "currency": gateway_response.get("currency"),
                "payment_id": gateway_response.get("payment_id"),
                "speed_requested": gateway_response.get("speed_requested"),
                "speed_processed": gateway_response.get("speed_processed"),
            }
            _recalculate_after_refund_change(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
            )

        _invoke_refund_outbox_hook(
            db,
            on_before_commit=on_before_commit,
            event_kind="dispatch_converged",
            refund=refund,
            capture_conflicts=locked_conflicts,
        )
        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise


def _submit_refund_core(
    db: Session,
    *,
    refund_id: uuid.UUID,
    business_id: uuid.UUID | None,
    require_marketplace: bool = False,
    require_orphaned: bool = False,
    preserve_processing_on_timeout: bool = False,
) -> Refund:
    # --------------------------------------------------
    # 1. Read identifiers without acquiring locks.
    # --------------------------------------------------
    hint_stmt = (
        select(
            Refund.id,
            Refund.payment_id,
            Refund.return_id,
            Refund.is_orphaned_capture_refund,
            Payment.order_id,
            Order.business_id.label("order_business_id"),
        )
        .join(Payment, Refund.payment_id == Payment.id)
        .join(Order, Order.id == Payment.order_id)
        .where(Refund.id == refund_id)
    )
    if business_id is not None:
        hint_stmt = hint_stmt.where(Payment.business_id == business_id)

    refund_hint = db.execute(hint_stmt).one_or_none()
    if not refund_hint:
        raise ValueError("Refund not found")

    if require_marketplace:
        if refund_hint.order_business_id is not None or refund_hint.is_orphaned_capture_refund:
            raise ValueError("Only marketplace refunds are supported here")
    if require_orphaned:
        if refund_hint.order_business_id is not None or not refund_hint.is_orphaned_capture_refund:
            raise ValueError("Only orphaned capture refunds are supported here")

    payment_id = refund_hint.payment_id
    order_id = refund_hint.order_id
    return_id = refund_hint.return_id

    db.rollback()

    # --------------------------------------------------
    # 2. Lock records in canonical order and commit 'processing'
    #    strictly from 'pending' before any external gateway call.
    # --------------------------------------------------
    try:
        order, seller_orders, _, payment, locked_conflicts, refund = (
            _lock_refund_hierarchy_with_conflicts(
                db,
                order_id=order_id,
                return_id=return_id,
                payment_id=payment_id,
                refund_id=refund_id,
                business_id=business_id,
                lock_capture_conflicts=bool(refund_hint.is_orphaned_capture_refund),
            )
        )

        if not order:
            raise ValueError("Associated order not found")
        if require_marketplace and order.business_id is not None:
            raise ValueError("Only marketplace refunds are supported here")
        if not payment:
            raise ValueError("Associated payment not found")
        if not refund:
            raise ValueError("Refund not found")
        if require_marketplace and refund.is_orphaned_capture_refund:
            raise ValueError("Orphaned capture refunds cannot be submitted here")
        if require_orphaned and not refund.is_orphaned_capture_refund:
            raise ValueError("Only orphaned capture refunds are supported here")

        if refund.is_orphaned_capture_refund:
            matched_conflict = _validate_locked_conflict_associations(
                order=order,
                payment=payment,
                refund=refund,
                capture_conflicts=locked_conflicts,
            )
            if matched_conflict is not None and matched_conflict.status != "open":
                raise CaptureConflictAlreadyResolvedError(
                    f"Capture conflict is already resolved with status '{matched_conflict.status}'"
                )

        if refund.provider != "razorpay":
            raise ValueError("Unsupported refund provider")

        if refund.status != "pending":
            raise ValueError("Only pending refunds can be submitted")

        if refund.provider_refund_id is not None:
            raise ValueError(
                "Refund already has a gateway refund ID; synchronize or reconcile instead"
            )

        gateway_payment_id = resolve_refund_gateway_payment_id(
            payment=payment, refund=refund
        )

        refund.status = "processing"
        expected_currency = refund.currency
        amount_in_paise = int(
            (Decimal(str(refund.amount)) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        refund_number = refund.refund_number
        refund_speed = refund.speed_requested
        lock_conflicts = bool(refund.is_orphaned_capture_refund)

        db.commit()

    except Exception:
        db.rollback()
        raise

    return _dispatch_razorpay_refund_and_converge(
        db,
        refund_id=refund_id,
        order_id=order_id,
        return_id=return_id,
        payment_id=payment_id,
        business_id=business_id,
        gateway_payment_id=gateway_payment_id,
        expected_currency=expected_currency,
        amount_in_paise=amount_in_paise,
        refund_number=refund_number,
        speed_requested=refund_speed,
        require_marketplace=require_marketplace,
        preserve_processing_on_timeout=preserve_processing_on_timeout,
        lock_capture_conflicts=lock_conflicts,
    )


def submit_refund_to_razorpay(
    db: Session,
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
) -> Refund:
    return _submit_refund_core(
        db,
        refund_id=refund_id,
        business_id=business_id,
        require_marketplace=False,
        preserve_processing_on_timeout=False,
    )


def _sync_missing_marketplace_refund_id(
    db: Session,
    *,
    refund_id: uuid.UUID,
    order_id: uuid.UUID,
    return_id: uuid.UUID | None,
    payment_id: uuid.UUID,
    hint_provider_payment_id: str | None,
    hint_refund_number: str,
    require_marketplace: bool = True,
    require_orphaned: bool = False,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None = None,
) -> Refund:
    """
    Safely recover and synchronize a marketplace or orphaned 'processing' refund
    whose provider_refund_id is NULL (e.g. after timeout or process crash) using
    exact receipt + exact payment_id matching without resubmitting create_razorpay_refund.
    """
    if not hint_provider_payment_id:
        raise ValueError("Gateway payment ID is missing")

    db.rollback()

    gateway_refunds = fetch_razorpay_payment_refunds(hint_provider_payment_id)
    matched = match_razorpay_refund_by_receipt(
        gateway_refunds,
        refund_number=hint_refund_number,
        provider_payment_id=hint_provider_payment_id,
    )

    gateway_refund_id: str | None = None
    gateway_status: str | None = None
    if matched is not None:
        gateway_refund_id = matched.get("id")
        gateway_status = matched.get("status")
        if not gateway_refund_id:
            raise ValueError("Gateway refund ID is missing")
        if gateway_status not in {"pending", "processed", "failed"}:
            raise ValueError("Unknown refund status from gateway")

    try:
        order, seller_orders, _, payment, locked_conflicts, refund = (
            _lock_refund_hierarchy_with_conflicts(
                db,
                order_id=order_id,
                return_id=return_id,
                payment_id=payment_id,
                refund_id=refund_id,
                business_id=None,
                lock_capture_conflicts=True,
            )
        )

        if not order:
            raise ValueError("Associated order not found")
        if order.business_id is not None:
            raise ValueError("Only marketplace refunds are supported here")
        if not payment:
            raise ValueError("Associated payment not found")
        if not refund:
            raise ValueError("Refund not found")
        if require_marketplace and refund.is_orphaned_capture_refund:
            raise ValueError("Only marketplace refunds are supported here")
        if require_orphaned and not refund.is_orphaned_capture_refund:
            raise ValueError("Only orphaned capture refunds are supported here")

        if matched is None:
            if refund.status == "processed":
                finalize_processed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
            elif refund.status == "failed":
                handle_failed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
            _invoke_refund_outbox_hook(
                db,
                on_before_commit=on_before_commit,
                event_kind="sync_missing_id_not_found",
                refund=refund,
                capture_conflicts=locked_conflicts,
            )
            db.commit()
            db.refresh(refund)
            return refund

        if (matched.get("receipt") or "").strip().upper() != refund.refund_number.strip().upper():
            raise ValueError("Gateway refund receipt mismatch")
        expected_gateway_payment_id = resolve_refund_gateway_payment_id(
            payment=payment, refund=refund
        )
        if matched.get("payment_id") != expected_gateway_payment_id:
            raise ValueError("Gateway payment does not match internal payment")
        expected_paise = int(
            (Decimal(str(refund.amount)) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        if int(matched.get("amount", -1)) != expected_paise:
            raise ValueError("Refund amount mismatch")
        if matched.get("currency") != refund.currency:
            raise ValueError("Refund currency mismatch")

        if refund.provider_refund_id and refund.provider_refund_id != gateway_refund_id:
            raise ValueError("Refund reference changed")

        refund.provider_refund_id = gateway_refund_id

        if refund.status in {"processed", "failed"} and refund.status != gateway_status:
            raise ValueError(
                "Refund has already reached a different terminal status"
            )

        if gateway_status == "processed":
            finalize_processed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=matched,
                capture_conflicts=locked_conflicts,
            )
        elif gateway_status == "failed":
            handle_failed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=matched,
                capture_conflicts=locked_conflicts,
            )
        else:
            refund.status = "processing"
            refund.speed_requested = matched.get("speed_requested", refund.speed_requested)
            refund.speed_processed = matched.get("speed_processed")
            refund.gateway_response = matched
            _recalculate_after_refund_change(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
            )

        _invoke_refund_outbox_hook(
            db,
            on_before_commit=on_before_commit,
            event_kind="sync_converged",
            refund=refund,
            capture_conflicts=locked_conflicts,
        )
        db.commit()
        db.refresh(refund)
        return refund
    except Exception:
        db.rollback()
        raise


def _sync_refund_status_core(
    db: Session,
    *,
    refund_id: uuid.UUID,
    business_id: uuid.UUID | None,
    require_marketplace: bool = False,
    require_orphaned: bool = False,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None = None,
) -> Refund:
    # --------------------------------------------------
    # 1. Read identifiers without acquiring row locks.
    # --------------------------------------------------
    hint_stmt = (
        select(
            Refund.id,
            Refund.payment_id,
            Refund.provider_refund_id,
            Refund.refund_number,
            Refund.status,
            Refund.return_id,
            Refund.provider_payment_id.label("refund_provider_payment_id"),
            Refund.is_orphaned_capture_refund,
            Payment.order_id,
            Payment.provider_payment_id,
            Order.business_id.label("order_business_id"),
        )
        .join(Payment, Refund.payment_id == Payment.id)
        .join(Order, Order.id == Payment.order_id)
        .where(Refund.id == refund_id)
    )
    if business_id is not None:
        hint_stmt = hint_stmt.where(Payment.business_id == business_id)

    refund_hint = db.execute(hint_stmt).one_or_none()
    if not refund_hint:
        raise ValueError("Refund not found")

    if require_marketplace:
        if refund_hint.order_business_id is not None or refund_hint.is_orphaned_capture_refund:
            raise ValueError("Only marketplace refunds are supported here")
    if require_orphaned:
        if refund_hint.order_business_id is not None or not refund_hint.is_orphaned_capture_refund:
            raise ValueError("Only orphaned capture refunds are supported here")

    effective_hint_payment_id = (
        refund_hint.refund_provider_payment_id
        if refund_hint.is_orphaned_capture_refund
        else refund_hint.provider_payment_id
    )

    gateway_refund_id = refund_hint.provider_refund_id
    if not gateway_refund_id:
        if require_marketplace or require_orphaned:
            if refund_hint.status == "processing":
                return _sync_missing_marketplace_refund_id(
                    db,
                    refund_id=refund_hint.id,
                    order_id=refund_hint.order_id,
                    return_id=refund_hint.return_id,
                    payment_id=refund_hint.payment_id,
                    hint_provider_payment_id=effective_hint_payment_id,
                    hint_refund_number=refund_hint.refund_number,
                    require_marketplace=require_marketplace,
                    require_orphaned=require_orphaned,
                    on_before_commit=on_before_commit,
                )
            raise ValueError(
                "Only processing marketplace refunds without a gateway refund ID can be recovered via sync"
            )
        raise ValueError("Razorpay refund ID is missing")

    payment_id = refund_hint.payment_id
    order_id = refund_hint.order_id
    return_id = refund_hint.return_id

    # End the read transaction before external Razorpay network I/O.
    db.rollback()

    # --------------------------------------------------
    # 2. Fetch refund status outside DB locks/transactions.
    # --------------------------------------------------
    gateway_response = fetch_razorpay_refund(gateway_refund_id)

    if gateway_response.get("id") != gateway_refund_id:
        raise ValueError("Gateway refund ID mismatch")

    if not gateway_response.get("payment_id"):
        raise ValueError("Gateway payment ID is missing")

    gateway_status = gateway_response.get("status")
    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Unknown refund status from gateway")

    try:
        # --------------------------------------------------
        # 3. Acquire canonical locks and revalidate live DB state.
        # --------------------------------------------------
        order, seller_orders, _, payment, locked_conflicts, refund = (
            _lock_refund_hierarchy_with_conflicts(
                db,
                order_id=order_id,
                return_id=return_id,
                payment_id=payment_id,
                refund_id=refund_id,
                business_id=business_id,
                lock_capture_conflicts=bool(refund_hint.is_orphaned_capture_refund),
            )
        )

        if not order:
            raise ValueError("Associated order not found")
        if require_marketplace and order.business_id is not None:
            raise ValueError("Only marketplace refunds are supported here")
        if not payment:
            raise ValueError("Associated payment not found")
        if not refund:
            raise ValueError("Refund not found")

        if refund.provider_refund_id != gateway_refund_id:
            raise ValueError("Refund reference changed")

        if payment.order_id != order.id:
            raise ValueError("Payment order mismatch")

        expected_gateway_payment_id = resolve_refund_gateway_payment_id(
            payment=payment, refund=refund
        )
        if gateway_response.get("payment_id") != expected_gateway_payment_id:
            raise ValueError("Gateway payment does not match internal payment")

        if int(gateway_response.get("amount", -1)) != int(
            (Decimal(str(refund.amount)) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        ):
            raise ValueError("Refund amount mismatch")

        if gateway_response.get("currency") != refund.currency:
            raise ValueError("Refund currency mismatch")

        gw_receipt = _extract_gateway_refund_receipt(gateway_response)
        if (
            gw_receipt is not None
            and gw_receipt.upper() != refund.refund_number.strip().upper()
        ):
            raise ValueError("Gateway refund receipt mismatch")

        if refund.status in {"processed", "failed"} and refund.status != gateway_status:
            raise ValueError(
                "Refund has already reached a different terminal status"
            )

        if gateway_status == "processed":
            finalize_processed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=gateway_response,
                capture_conflicts=locked_conflicts,
            )
        elif gateway_status == "failed":
            handle_failed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=gateway_response,
                capture_conflicts=locked_conflicts,
            )
        else:
            refund.status = (
                "processing"
                if (require_marketplace or require_orphaned or refund.is_orphaned_capture_refund)
                and gateway_status == "pending"
                else gateway_status
            )
            refund.speed_requested = gateway_response.get(
                "speed_requested",
                refund.speed_requested,
            )
            refund.speed_processed = gateway_response.get("speed_processed")
            refund.gateway_response = {
                "id": gateway_response.get("id"),
                "status": gateway_status,
                "amount": gateway_response.get("amount"),
                "currency": gateway_response.get("currency"),
                "payment_id": gateway_response.get("payment_id"),
                "speed_requested": gateway_response.get("speed_requested"),
                "speed_processed": gateway_response.get("speed_processed"),
                "acquirer_data": gateway_response.get("acquirer_data"),
            }
            _recalculate_after_refund_change(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
            )

        _invoke_refund_outbox_hook(
            db,
            on_before_commit=on_before_commit,
            event_kind="sync_converged",
            refund=refund,
            capture_conflicts=locked_conflicts,
        )
        db.commit()
        db.refresh(refund)

        return refund

    except Exception:
        db.rollback()
        raise


def sync_refund_status(
    db: Session,
    business_id: uuid.UUID,
    refund_id: uuid.UUID,
) -> Refund:
    return _sync_refund_status_core(
        db,
        refund_id=refund_id,
        business_id=business_id,
        require_marketplace=False,
    )
    
    
def initiate_return_refund(
    db: Session,
    business_id: uuid.UUID,
    return_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
) -> list[Refund]:

    refund_ids = []

    try:
        # 1. Read return identifiers without locking.
        ret_hint = db.execute(
            select(Return.id, Return.order_id).where(
                Return.id == return_id,
                Return.business_id == business_id,
            )
        ).one_or_none()

        if not ret_hint:
            raise ValueError("Return request not found")

        # 2. Lock in canonical order: Order -> SellerOrder (id ASC) -> Return (id ASC).
        order, _, return_request, _, _ = _lock_refund_hierarchy(
            db,
            order_id=ret_hint.order_id,
            return_id=return_id,
            business_id=business_id,
        )

        if not order:
            raise ValueError("Order not found")

        if not return_request:
            raise ValueError("Return request not found")

        if return_request.status != "completed":
            raise ValueError(
                "Refunds can only be initiated for completed returns"
            )

        # 3. Prevent duplicate refund creation (locking existing Refund rows in ID ASC order).
        existing_refunds = db.execute(
            select(Refund.id)
            .where(Refund.return_id == return_id)
            .order_by(Refund.id.asc())
            .with_for_update()
        ).scalars().all()

        if existing_refunds:
            raise ValueError(
                "Refunds have already been initiated for this return"
            )

        # 4. Calculate the refund amount.
        return_items = db.execute(
            select(ReturnItem, OrderItem)
            .join(
                ShipmentItem,
                ShipmentItem.id == ReturnItem.shipment_item_id,
            )
            .join(
                OrderItem,
                OrderItem.id == ShipmentItem.order_item_id,
            )
            .where(ReturnItem.return_id == return_id)
        ).all()

        refund_amount = Decimal("0.00")

        for return_item, order_item in return_items:
            refund_amount += (
                Decimal(str(order_item.unit_price))
                * return_item.quantity
            )

        refund_amount = refund_amount.quantize(Decimal("0.01"))

        if refund_amount <= 0:
            raise ValueError("No refundable amount found")

        # 5. Lock eligible payments in canonical ascending order.
        payments = db.execute(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.business_id == business_id,
                Payment.provider == "razorpay",
                Payment.status.in_(
                    REFUNDABLE_PAYMENT_STATUSES
                ),
            )
            .order_by(Payment.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        remaining_amount = refund_amount

        # 6. Lock any existing payment refunds in ascending ID order & allocate.
        if payments:
            db.execute(
                select(Refund.id)
                .where(Refund.payment_id.in_([p.id for p in payments]))
                .order_by(Refund.id.asc())
                .with_for_update()
            ).scalars().all()

        for payment in payments:

            if remaining_amount <= 0:
                break

            reserved_amount = db.execute(
                select(
                    func.coalesce(
                        func.sum(Refund.amount),
                        0,
                    )
                ).where(
                    Refund.payment_id == payment.id,
                    Refund.is_orphaned_capture_refund.is_(False),
                    Refund.status.in_(
                        ACTIVE_REFUND_STATUSES | {"processed"}
                    ),
                )
            ).scalar_one()

            refundable_balance = (
                Decimal(str(payment.amount))
                - Decimal(str(reserved_amount))
            )

            if refundable_balance <= 0:
                continue

            allocation = min(
                remaining_amount,
                refundable_balance,
            )

            refund = _create_refund_record(
                db=db,
                payment=payment,
                refund_data=RefundCreate(
                    amount=allocation,
                    reason=f"Return {return_request.return_number}",
                    speed_requested="normal",
                ),
                user_id=user_id,
            )

            refund.return_id = return_id

            db.flush()

            refund_ids.append(refund.id)
            remaining_amount -= allocation

        if remaining_amount > 0:
            raise ValueError(
                f"Insufficient refundable payment balance. "
                f"Remaining amount: {remaining_amount}"
            )

        # 7. Commit all refund records together.
        db.commit()

    except Exception:
        db.rollback()
        raise

    # 8. Submit refunds after committing.
    for refund_id in refund_ids:
        try:
            submit_refund_to_razorpay(
                db=db,
                business_id=business_id,
                refund_id=refund_id,
            )

        except Exception:
            logger.exception(
                "Failed to submit refund %s to Razorpay",
                refund_id,
            )
            db.rollback()

    # Return every persisted refund associated with this return,
    # regardless of whether Razorpay submission succeeded.
    return db.execute(
        select(Refund)
        .where(Refund.return_id == return_id)
        .order_by(Refund.created_at)
    ).scalars().all()


def get_business_refunds(
    db: Session,
    business_id: uuid.UUID,
    page: int = 1,
    page_size: int = 10,
    status: str | None = None,
    order_id: uuid.UUID | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    stmt = (
        select(Refund)
        .join(Payment, Refund.payment_id == Payment.id)
        .where(Payment.business_id == business_id)
    )

    if status:
        stmt = stmt.where(Refund.status == status)

    if order_id:
        stmt = stmt.where(Refund.order_id == order_id)

    stmt = apply_sorting(
        stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


# ---------------------------------------------------------------------------
# Marketplace Eligibility & Admin Refund Creation / Submission / Sync
# ---------------------------------------------------------------------------


def _get_refundable_marketplace_payments(
    db: Session,
    *,
    order: Order,
    currency: str,
    lock: bool,
) -> list[Payment]:
    stmt = (
        select(Payment)
        .where(
            Payment.order_id == order.id,
            Payment.business_id.is_(None),
            Payment.provider == "razorpay",
            Payment.status.in_(REFUNDABLE_PAYMENT_STATUSES),
        )
        .order_by(Payment.id.asc())
    )
    if lock:
        stmt = stmt.execution_options(populate_existing=True).with_for_update()
    payments = db.execute(stmt).scalars().all()
    norm_currency = currency.strip().upper()
    for p in payments:
        if p.currency.strip().upper() != norm_currency:
            raise ValueError(
                f"Currency mismatch between Order/SellerOrder ({norm_currency}) and Payment ({p.currency})"
            )
    return payments


def _lock_order_refund_rows(db: Session, *, order_id: uuid.UUID) -> list[Refund]:
    return (
        db.execute(
            select(Refund)
            .where(
                Refund.order_id == order_id,
                Refund.is_orphaned_capture_refund.is_(False),
            )
            .order_by(Refund.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )


def _compute_payment_refundable_balances(
    db: Session,
    *,
    payments: list[Payment],
) -> tuple[Decimal, list[tuple[Payment, Decimal]]]:
    eligible_balances: list[tuple[Payment, Decimal]] = []
    total_balance = Decimal("0.00")
    for payment in payments:
        if not payment.provider_payment_id:
            continue
        reserved_raw = db.execute(
            select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.payment_id == payment.id,
                Refund.is_orphaned_capture_refund.is_(False),
                Refund.status.in_(ACTIVE_REFUND_STATUSES | {"processed"}),
            )
        ).scalar_one()
        reserved = Decimal(str(reserved_raw)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        rem = max(
            Decimal("0.00"),
            Decimal(str(payment.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            - reserved,
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        eligible_balances.append((payment, rem))
        total_balance += rem
    return total_balance.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), eligible_balances


def _calculate_marketplace_return_refund_eligibility_locked(
    db: Session,
    *,
    return_request: Return,
    order: Order,
    seller_order: SellerOrder,
    payments: list[Payment],
) -> dict:
    if order.business_id is not None:
        raise ValueError("Legacy single-business orders must use legacy return refund service")
    if return_request.seller_order_id is None or return_request.seller_order_id != seller_order.id:
        raise ValueError("Return must belong to the specified SellerOrder")
    if seller_order.marketplace_order_id != order.id:
        raise ValueError("SellerOrder does not belong to parent Order")
    if seller_order.business_id != return_request.business_id:
        raise ValueError("Return business does not match SellerOrder seller")
    if return_request.status != "completed":
        raise ValueError("Refunds can only be initiated for completed returns")

    order_curr = (order.currency or "").strip().upper()
    so_curr = (seller_order.currency or "").strip().upper()
    if order_curr != so_curr or len(so_curr) != 3:
        raise ValueError(
            f"Currency mismatch between Order ({order.currency}) and SellerOrder ({seller_order.currency})"
        )

    return_items = db.execute(
        select(ReturnItem, OrderItem, Shipment)
        .join(ShipmentItem, ShipmentItem.id == ReturnItem.shipment_item_id)
        .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
        .join(OrderItem, OrderItem.id == ShipmentItem.order_item_id)
        .where(ReturnItem.return_id == return_request.id)
        .order_by(ReturnItem.id.asc())
    ).all()
    if not return_items:
        raise ValueError("Return contains no items to refund")

    raw_merchandise_value = Decimal("0.00")
    raw_tax_value = Decimal("0.00")
    this_return_units = 0
    for return_item, order_item, shipment in return_items:
        if order_item.seller_order_id != seller_order.id or shipment.seller_order_id != seller_order.id:
            raise ValueError("Return item does not belong to this SellerOrder")
        raw_merchandise_value += Decimal(str(order_item.unit_price)) * return_item.quantity
        item_tax_total = Decimal(str(getattr(order_item, "tax_amount", None) or "0.00")).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if item_tax_total > Decimal("0.00") and order_item.quantity > 0:
            raw_tax_value += (
                item_tax_total * Decimal(return_item.quantity) / Decimal(order_item.quantity)
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        this_return_units += return_item.quantity
    raw_merchandise_value = raw_merchandise_value.quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    raw_tax_value = raw_tax_value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    so_subtotal = Decimal(str(seller_order.subtotal)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    so_discount = Decimal(str(seller_order.discount_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    so_tax = Decimal(str(getattr(seller_order, "tax_amount", None) or "0.00")).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    so_total = Decimal(str(seller_order.total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    commissionable_base = max(Decimal("0.00"), so_subtotal - so_discount).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    total_so_units = int(
        db.execute(
            select(func.coalesce(func.sum(OrderItem.quantity), 0)).where(
                OrderItem.seller_order_id == seller_order.id
            )
        ).scalar_one()
    )

    # Prior returns on the same SellerOrder that already have active or processed return refunds.
    other_return_refund_exists = exists(
        select(Refund.id).where(
            Refund.return_id == Return.id,
            Refund.is_orphaned_capture_refund.is_(False),
            Refund.status.in_(ACTIVE_REFUND_STATUSES | {"processed"}),
        )
    )
    prior_return_rows = db.execute(
        select(
            Return.id,
            ReturnItem.quantity,
            OrderItem.unit_price,
        )
        .join(ReturnItem, ReturnItem.return_id == Return.id)
        .join(ShipmentItem, ShipmentItem.id == ReturnItem.shipment_item_id)
        .join(OrderItem, OrderItem.id == ShipmentItem.order_item_id)
        .where(
            Return.seller_order_id == seller_order.id,
            Return.id != return_request.id,
            other_return_refund_exists,
        )
    ).all()

    prior_vals_by_return: dict[uuid.UUID, Decimal] = {}
    prior_refunded_units = 0
    for r_id, qty, unit_price in prior_return_rows:
        qty_int = int(qty)
        prior_refunded_units += qty_int
        prior_vals_by_return[r_id] = (
            prior_vals_by_return.get(r_id, Decimal("0.00"))
            + Decimal(str(unit_price)) * qty_int
        )

    if so_subtotal <= Decimal("0.00") or commissionable_base <= Decimal("0.00"):
        return_specific_cap = Decimal("0.00")
    elif so_discount == Decimal("0.00"):
        return_specific_cap = raw_merchandise_value
    else:
        prior_nominal_net_total = Decimal("0.00")
        for r_raw in prior_vals_by_return.values():
            r_quant = r_raw.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            prior_nominal_net_total += (
                r_quant * commissionable_base / so_subtotal
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        is_final_merchandise_return = (
            total_so_units > 0 and (prior_refunded_units + this_return_units) >= total_so_units
        )
        if is_final_merchandise_return:
            return_specific_cap = max(
                Decimal("0.00"), commissionable_base - prior_nominal_net_total
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        else:
            return_specific_cap = (
                raw_merchandise_value * commissionable_base / so_subtotal
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        return_specific_cap = min(
            return_specific_cap, raw_merchandise_value, commissionable_base
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    reserved_so_raw = db.execute(
        select(
            func.coalesce(func.sum(Refund.amount), 0),
            func.coalesce(
                func.sum(func.coalesce(Refund.commissionable_refund_amount, Refund.amount)),
                0,
            ),
            func.coalesce(func.sum(Refund.tax_refund_amount), 0),
        ).where(
            Refund.seller_order_id == seller_order.id,
            Refund.is_orphaned_capture_refund.is_(False),
            Refund.status.in_(ACTIVE_REFUND_STATUSES | {"processed"}),
        )
    ).one()
    reserved_so_total = Decimal(str(reserved_so_raw[0])).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    reserved_so_merch = Decimal(str(reserved_so_raw[1])).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    reserved_so_tax = Decimal(str(reserved_so_raw[2])).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    seller_order_total_remaining = max(
        Decimal("0.00"), so_total - reserved_so_total
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    seller_order_merchandise_remaining = max(
        Decimal("0.00"), commissionable_base - reserved_so_merch
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    seller_order_tax_remaining = max(
        Decimal("0.00"), so_tax - reserved_so_tax
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    # Exact final-return adjustment for tax rounding drift across partial returns.
    is_final_tax_return = (
        total_so_units > 0 and (prior_refunded_units + this_return_units) >= total_so_units
    )
    return_tax_cap = (
        seller_order_tax_remaining
        if is_final_tax_return
        else min(raw_tax_value, seller_order_tax_remaining)
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    # Ordinary merchandise returns exclude shipping; tax refund is tracked separately.
    seller_order_refundable_balance = min(
        seller_order_total_remaining,
        seller_order_merchandise_remaining + seller_order_tax_remaining,
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    payment_refundable_balance, _ = _compute_payment_refundable_balances(
        db, payments=payments
    )

    existing_for_return = db.execute(
        select(Refund.id)
        .where(
            Refund.return_id == return_request.id,
            Refund.is_orphaned_capture_refund.is_(False),
            Refund.status.in_(ACTIVE_REFUND_STATUSES | {"processed"}),
        )
        .limit(1)
    ).scalar_one_or_none()
    has_existing = existing_for_return is not None

    max_refundable = (
        Decimal("0.00")
        if has_existing
        else min(
            return_specific_cap + return_tax_cap,
            seller_order_refundable_balance,
            payment_refundable_balance,
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    )

    return {
        "order_id": order.id,
        "seller_order_id": seller_order.id,
        "return_id": return_request.id,
        "currency": so_curr,
        "raw_merchandise_value": raw_merchandise_value,
        "commissionable_base": commissionable_base,
        "return_specific_cap": return_specific_cap,
        "return_tax_cap": return_tax_cap,
        "seller_order_total_remaining": seller_order_total_remaining,
        "seller_order_merchandise_remaining": seller_order_merchandise_remaining,
        "seller_order_tax_remaining": seller_order_tax_remaining,
        "seller_order_refundable_balance": seller_order_refundable_balance,
        "payment_refundable_balance": payment_refundable_balance,
        "max_refundable_amount": max_refundable,
        "has_active_or_processed_refund": has_existing,
        "shipping_excluded": True,
    }


def calculate_marketplace_return_refund_eligibility(
    db: Session,
    *,
    return_id: uuid.UUID | None = None,
    return_request: Return | None = None,
    order: Order | None = None,
    seller_order: SellerOrder | None = None,
    payments: list[Payment] | None = None,
) -> dict:
    """
    Calculate server-side Decimal eligibility caps for a completed marketplace Return.
    Excludes shipping and accounts for proportional discounts and final remainder adjustments.
    """
    if return_request is None:
        if return_id is None:
            raise ValueError("return_id or return_request is required")
        return_request = db.get(Return, return_id)
        if return_request is None:
            raise ValueError("Return request not found")

    if order is None:
        order = db.get(Order, return_request.order_id)
        if order is None:
            raise ValueError("Order not found")

    if seller_order is None:
        if return_request.seller_order_id is None:
            raise ValueError("Return is not associated with a SellerOrder")
        seller_order = db.get(SellerOrder, return_request.seller_order_id)
        if seller_order is None:
            raise ValueError("SellerOrder not found")

    if payments is None:
        payments = _get_refundable_marketplace_payments(
            db, order=order, currency=seller_order.currency, lock=False
        )

    return _calculate_marketplace_return_refund_eligibility_locked(
        db,
        return_request=return_request,
        order=order,
        seller_order=seller_order,
        payments=payments,
    )


def initiate_marketplace_return_refund(
    db: Session,
    *,
    return_id: uuid.UUID,
    actor_user: User,
    override_amount: Decimal | None = None,
    override_reason: str | None = None,
    reason: str | None = None,
    speed_requested: str = "normal",
) -> Refund:
    """
    Admin-only creation and gateway submission of a marketplace return refund.

    Follows canonical lock order (Order -> SellerOrder (id ASC) -> Return (id ASC) -> Payment (id ASC) -> Refund (id ASC)),
    commits Refund(status='processing') to durably reserve balance before calling Razorpay,
    executes the gateway call outside all DB locks, and leaves ambiguous timeouts in 'processing'.
    """
    _require_marketplace_admin(actor_user)
    if speed_requested not in {"normal", "optimum"}:
        raise ValueError("speed_requested must be 'normal' or 'optimum'")

    norm_override_reason = (override_reason or "").strip() if override_reason is not None else ""
    quant_override: Decimal | None = None
    if override_amount is not None:
        quant_override = _require_decimal(override_amount, "override_amount").quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if quant_override <= Decimal("0.00"):
            raise ValueError("override_amount must be positive")
        if not norm_override_reason:
            raise ValueError(
                "A non-empty override_reason is required when overriding refund amount"
            )

    # 1. Lock-free scalar lookup.
    ret_hint = db.execute(
        select(
            Return.id,
            Return.order_id,
            Return.seller_order_id,
            Order.business_id.label("order_business_id"),
        )
        .join(Order, Order.id == Return.order_id)
        .where(Return.id == return_id)
    ).one_or_none()
    if ret_hint is None:
        raise ValueError("Return request not found")
    if ret_hint.order_business_id is not None:
        raise ValueError("Legacy single-business returns must use legacy return refund endpoint")
    if ret_hint.seller_order_id is None:
        raise ValueError("Return must belong to a SellerOrder")

    hint_order_id = ret_hint.order_id
    hint_so_id = ret_hint.seller_order_id
    db.rollback()

    # 2. Canonical lock reservation transaction (TX1).
    try:
        order, seller_orders, return_request, _, _ = _lock_refund_hierarchy(
            db,
            order_id=hint_order_id,
            return_id=return_id,
        )
        if not order:
            raise ValueError("Order not found")
        if order.business_id is not None:
            raise ValueError("Legacy single-business returns must use legacy return refund endpoint")
        if not return_request:
            raise ValueError("Return request not found")
        if return_request.status != "completed":
            raise ValueError("Refunds can only be initiated for completed returns")

        seller_order = next((so for so in seller_orders if so.id == hint_so_id), None)
        if seller_order is None:
            raise ValueError("SellerOrder not found")

        if order.payment_status != "paid":
            raise ValueError("Only paid marketplace orders can be refunded")

        payments = _get_refundable_marketplace_payments(
            db, order=order, currency=seller_order.currency, lock=True
        )
        _lock_order_refund_rows(db, order_id=order.id)

        eligibility = _calculate_marketplace_return_refund_eligibility_locked(
            db,
            return_request=return_request,
            order=order,
            seller_order=seller_order,
            payments=payments,
        )
        if eligibility["has_active_or_processed_refund"]:
            raise ValueError("Refund already initiated or processed for this return")

        return_combined_cap = (
            eligibility["return_specific_cap"] + eligibility.get("return_tax_cap", Decimal("0.00"))
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if return_combined_cap <= Decimal("0.00"):
            raise ValueError("No eligible return refund balance found")

        if quant_override is not None:
            if quant_override > return_combined_cap:
                raise ValueError(
                    "Override amount cannot exceed the eligible return amount "
                    f"of {return_combined_cap}"
                )
            refund_amount = quant_override
            audit_reason = f"Return {return_request.return_number} override: {norm_override_reason}"
        else:
            refund_amount = return_combined_cap
            clean_reason = reason.strip() if reason and reason.strip() else None
            audit_reason = (
                f"Return {return_request.return_number}: {clean_reason}"
                if clean_reason
                else f"Return {return_request.return_number}"
            )

        if refund_amount > eligibility["payment_refundable_balance"]:
            raise ValueError(
                f"Refund amount exceeds Payment refundable balance of "
                f"{eligibility['payment_refundable_balance']}"
            )
        if refund_amount > eligibility["seller_order_refundable_balance"]:
            raise ValueError(
                f"Refund amount exceeds SellerOrder refundable balance of "
                f"{eligibility['seller_order_refundable_balance']}"
            )
        if refund_amount > return_combined_cap:
            raise ValueError(
                f"Refund amount exceeds eligible return amount of "
                f"{return_combined_cap}"
            )

        # Keep merchandise (commissionable_refund_amount) and tax (tax_refund_amount) strictly separated.
        comm_refund_amount = min(
            refund_amount,
            eligibility["return_specific_cap"],
            eligibility["seller_order_merchandise_remaining"],
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        tax_refund_amount = min(
            max(Decimal("0.00"), refund_amount - comm_refund_amount),
            eligibility.get("return_tax_cap", Decimal("0.00")),
            eligibility.get("seller_order_tax_remaining", Decimal("0.00")),
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        _, payment_balances = _compute_payment_refundable_balances(db, payments=payments)
        target_payment = next(
            (p for p, bal in payment_balances if bal >= refund_amount),
            None,
        )
        if target_payment is None:
            raise ValueError("No single captured payment has sufficient refundable balance")

        refund = Refund(
            payment_id=target_payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            return_id=return_request.id,
            refund_number=generate_refund_number(),
            provider=target_payment.provider,
            provider_payment_id=target_payment.provider_payment_id,
            amount=refund_amount,
            commissionable_refund_amount=comm_refund_amount,
            tax_refund_amount=tax_refund_amount,
            refund_type="return",
            is_orphaned_capture_refund=False,
            currency=target_payment.currency,
            status="processing",
            reason=audit_reason[:500],
            speed_requested=speed_requested,
            initiated_by_user_id=actor_user.id,
        )
        db.add(refund)
        db.flush()
        notify_refund_initiated_in_tx(db, order, refund)
        gateway_payment_id = target_payment.provider_payment_id
        expected_currency = target_payment.currency
        payment_id = target_payment.id
        order_id = order.id
        resolved_return_id = return_request.id
        amount_in_paise = int(
            (Decimal(str(refund_amount)) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        refund_number = refund.refund_number
        db.commit()
        refund_id = refund.id
    except Exception:
        db.rollback()
        raise

    # 3. Submit to Razorpay once strictly outside DB locks/transactions.
    return _dispatch_razorpay_refund_and_converge(
        db,
        refund_id=refund_id,
        order_id=order_id,
        return_id=resolved_return_id,
        payment_id=payment_id,
        business_id=None,
        gateway_payment_id=gateway_payment_id,
        expected_currency=expected_currency,
        amount_in_paise=amount_in_paise,
        refund_number=refund_number,
        speed_requested=speed_requested,
        require_marketplace=True,
        preserve_processing_on_timeout=True,
    )


def initiate_marketplace_seller_order_refund(
    db: Session,
    *,
    seller_order_id: uuid.UUID,
    actor_user: User,
    amount: Decimal | None = None,
    include_shipping: bool = True,
    reason: str | None = None,
    speed_requested: str = "normal",
) -> Refund:
    """
    Admin-only cancellation refund for a cancelled marketplace SellerOrder.

    Goodwill / non-cancelled direct SellerOrder refunds are intentionally rejected.
    """
    _require_marketplace_admin(actor_user)
    if speed_requested not in {"normal", "optimum"}:
        raise ValueError("speed_requested must be 'normal' or 'optimum'")

    quant_amount: Decimal | None = None
    if amount is not None:
        quant_amount = _require_decimal(amount, "amount").quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if quant_amount <= Decimal("0.00"):
            raise ValueError("Refund amount must be positive")

    # 1. Lock-free scalar hint.
    so_hint = db.execute(
        select(
            SellerOrder.id,
            SellerOrder.marketplace_order_id,
            Order.business_id.label("order_business_id"),
        )
        .join(Order, Order.id == SellerOrder.marketplace_order_id)
        .where(SellerOrder.id == seller_order_id)
    ).one_or_none()
    if so_hint is None:
        raise ValueError("SellerOrder not found")
    if so_hint.order_business_id is not None:
        raise ValueError("Legacy orders cannot use marketplace cancellation refunds")

    hint_order_id = so_hint.marketplace_order_id
    db.rollback()

    # 2. Canonical lock reservation transaction (TX1).
    try:
        order, seller_orders, _, _, _ = _lock_refund_hierarchy(
            db,
            order_id=hint_order_id,
        )
        if not order:
            raise ValueError("Order not found")
        if order.business_id is not None:
            raise ValueError("Legacy orders cannot use marketplace cancellation refunds")

        seller_order = next((so for so in seller_orders if so.id == seller_order_id), None)
        if seller_order is None:
            raise ValueError("SellerOrder not found")

        if seller_order.status != "cancelled":
            raise ValueError(
                "Only cancelled SellerOrders can be refunded directly (goodwill refunds are not supported)"
            )
        if order.payment_status != "paid":
            raise ValueError("Only paid marketplace orders can be refunded")

        payments = _get_refundable_marketplace_payments(
            db, order=order, currency=seller_order.currency, lock=True
        )
        _lock_order_refund_rows(db, order_id=order.id)

        so_subtotal = Decimal(str(seller_order.subtotal)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        so_discount = Decimal(str(seller_order.discount_amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        so_shipping = Decimal(str(seller_order.shipping_fee)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        so_tax = Decimal(str(getattr(seller_order, "tax_amount", None) or "0.00")).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        so_total = Decimal(str(seller_order.total_amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        commissionable_base = max(Decimal("0.00"), so_subtotal - so_discount).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )

        reserved_raw = db.execute(
            select(
                func.coalesce(func.sum(Refund.amount), 0),
                func.coalesce(
                    func.sum(func.coalesce(Refund.commissionable_refund_amount, Refund.amount)),
                    0,
                ),
                func.coalesce(func.sum(Refund.tax_refund_amount), 0),
            ).where(
                Refund.seller_order_id == seller_order.id,
                Refund.is_orphaned_capture_refund.is_(False),
                Refund.status.in_(ACTIVE_REFUND_STATUSES | {"processed"}),
            )
        ).one()
        reserved_so_total = Decimal(str(reserved_raw[0])).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        reserved_so_comm = Decimal(str(reserved_raw[1])).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        reserved_so_tax = Decimal(str(reserved_raw[2])).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )

        remaining_so_total = max(Decimal("0.00"), so_total - reserved_so_total).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        remaining_so_comm = max(Decimal("0.00"), commissionable_base - reserved_so_comm).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        remaining_so_tax = max(Decimal("0.00"), so_tax - reserved_so_tax).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        already_refunded_shipping = max(
            Decimal("0.00"), reserved_so_total - reserved_so_comm - reserved_so_tax
        )
        so_shipping_component = max(
            Decimal("0.00"), min(so_shipping, so_total - commissionable_base - so_tax)
        )
        remaining_so_shipping = max(
            Decimal("0.00"), so_shipping_component - already_refunded_shipping
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        max_so_eligible = (
            remaining_so_comm + remaining_so_tax + remaining_so_shipping
            if include_shipping
            else remaining_so_comm + remaining_so_tax
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        max_so_eligible = min(max_so_eligible, remaining_so_total).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if max_so_eligible <= Decimal("0.00"):
            raise ValueError("SellerOrder has no remaining refundable balance")

        payment_refundable_balance, payment_balances = _compute_payment_refundable_balances(
            db, payments=payments
        )

        refund_amount = quant_amount if quant_amount is not None else max_so_eligible
        if refund_amount > max_so_eligible:
            raise ValueError(
                f"Refund amount exceeds SellerOrder refundable balance of {max_so_eligible}"
            )
        if refund_amount > payment_refundable_balance:
            raise ValueError(
                f"Refund amount exceeds Payment refundable balance of {payment_refundable_balance}"
            )

        # Strict separation: merchandise -> tax -> shipping.
        # Commission reversal applies strictly to commissionable_refund_amount only.
        commissionable_refund_amount = min(refund_amount, remaining_so_comm).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        tax_refund_amount = min(
            max(Decimal("0.00"), refund_amount - commissionable_refund_amount),
            remaining_so_tax,
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        target_payment = next(
            (p for p, bal in payment_balances if bal >= refund_amount),
            None,
        )
        if target_payment is None:
            raise ValueError("No single captured payment has sufficient refundable balance")

        clean_reason = reason.strip() if reason and reason.strip() else None
        audit_reason = (
            f"SellerOrder {seller_order.seller_order_number} cancellation: {clean_reason}"
            if clean_reason
            else f"SellerOrder {seller_order.seller_order_number} cancellation refund"
        )

        refund = Refund(
            payment_id=target_payment.id,
            order_id=order.id,
            seller_order_id=seller_order.id,
            return_id=None,
            refund_number=generate_refund_number(),
            provider=target_payment.provider,
            provider_payment_id=target_payment.provider_payment_id,
            amount=refund_amount,
            commissionable_refund_amount=commissionable_refund_amount,
            tax_refund_amount=tax_refund_amount,
            refund_type="cancellation",
            is_orphaned_capture_refund=False,
            currency=target_payment.currency,
            status="processing",
            reason=audit_reason[:500],
            speed_requested=speed_requested,
            initiated_by_user_id=actor_user.id,
        )
        db.add(refund)
        db.flush()
        notify_refund_initiated_in_tx(db, order, refund)
        gateway_payment_id = target_payment.provider_payment_id
        expected_currency = target_payment.currency
        payment_id = target_payment.id
        order_id = order.id
        amount_in_paise = int(
            (Decimal(str(refund_amount)) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        refund_number = refund.refund_number
        db.commit()
        refund_id = refund.id
    except Exception:
        db.rollback()
        raise

    # 3. Submit to Razorpay once strictly outside DB locks/transactions.
    return _dispatch_razorpay_refund_and_converge(
        db,
        refund_id=refund_id,
        order_id=order_id,
        return_id=None,
        payment_id=payment_id,
        business_id=None,
        gateway_payment_id=gateway_payment_id,
        expected_currency=expected_currency,
        amount_in_paise=amount_in_paise,
        refund_number=refund_number,
        speed_requested=speed_requested,
        require_marketplace=True,
        preserve_processing_on_timeout=True,
    )


def submit_marketplace_refund(
    db: Session,
    *,
    refund_id: uuid.UUID,
    actor_user: User,
) -> Refund:
    """
    Admin-only submission for a still-pending marketplace refund draft.

    Rejects refunds already in 'processing', 'processed', or 'failed' so a
    timed-out or in-flight refund can never be blindly resubmitted to Razorpay;
    use sync_marketplace_refund or reconcile_refund to recover those safely.
    """
    _require_marketplace_admin(actor_user)
    return _submit_refund_core(
        db,
        refund_id=refund_id,
        business_id=None,
        require_marketplace=True,
        preserve_processing_on_timeout=True,
    )


def sync_marketplace_refund(
    db: Session,
    *,
    refund_id: uuid.UUID,
    actor_user: User,
) -> Refund:
    """Admin-only status sync for a marketplace refund against Razorpay outside DB locks."""
    _require_marketplace_admin(actor_user)
    return _sync_refund_status_core(
        db,
        refund_id=refund_id,
        business_id=None,
        require_marketplace=True,
    )


def list_admin_marketplace_refunds(
    db: Session,
    *,
    actor_user: User,
    order_id: uuid.UUID | None = None,
    seller_order_id: uuid.UUID | None = None,
    return_id: uuid.UUID | None = None,
    business_id: uuid.UUID | None = None,
    status: str | None = None,
    refund_type: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    """Platform-wide paginated listing of marketplace refunds for MARKETPLACE_ADMIN."""
    _require_marketplace_admin(actor_user)

    stmt = (
        select(Refund)
        .join(Payment, Payment.id == Refund.payment_id)
        .join(Order, Order.id == Refund.order_id)
        .outerjoin(SellerOrder, SellerOrder.id == Refund.seller_order_id)
        .where(
            Order.business_id.is_(None),
            Refund.is_orphaned_capture_refund.is_(False),
        )
    )

    if order_id is not None:
        stmt = stmt.where(Refund.order_id == order_id)
    if seller_order_id is not None:
        stmt = stmt.where(Refund.seller_order_id == seller_order_id)
    if return_id is not None:
        stmt = stmt.where(Refund.return_id == return_id)
    if business_id is not None:
        stmt = stmt.where(SellerOrder.business_id == business_id)
    if status:
        stmt = stmt.where(Refund.status == status)
    if refund_type:
        stmt = stmt.where(Refund.refund_type == refund_type)

    stmt = apply_sorting(stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def get_admin_marketplace_refund_by_id(
    db: Session,
    *,
    refund_id: uuid.UUID,
    actor_user: User,
) -> Refund:
    """Fetch a single marketplace refund for MARKETPLACE_ADMIN; rejects legacy refunds."""
    _require_marketplace_admin(actor_user)

    row = db.execute(
        select(Refund, Order.business_id.label("order_business_id"))
        .join(Payment, Payment.id == Refund.payment_id)
        .join(Order, Order.id == Refund.order_id)
        .where(Refund.id == refund_id)
    ).one_or_none()
    if row is None:
        raise ValueError("Refund not found")

    refund, order_business_id = row
    if order_business_id is not None or refund.is_orphaned_capture_refund:
        raise ValueError("Only marketplace refunds are supported here")
    return refund


def list_customer_order_refunds(
    db: Session,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    """Read-only refund history for a customer's own marketplace Order."""
    owned_order = db.execute(
        select(Order.id).where(
            Order.id == order_id,
            Order.customer_id == customer_id,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if owned_order is None:
        raise ValueError("Order not found")

    stmt = (
        select(Refund)
        .join(Payment, Payment.id == Refund.payment_id)
        .where(
            Refund.order_id == owned_order,
            Payment.order_id == owned_order,
            Refund.is_orphaned_capture_refund.is_(False),
        )
    )
    if status:
        stmt = stmt.where(Refund.status == status)

    stmt = apply_sorting(stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def lookup_guest_order_refunds(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    """Read-only guest refund lookup enforcing Order.customer_id IS NULL and business_id IS NULL."""
    order_id = db.execute(
        select(Order.id).where(
            Order.order_number == order_number.strip().upper(),
            Order.customer_email == customer_email.strip().lower(),
            Order.business_id.is_(None),
            Order.customer_id.is_(None),
        )
    ).scalar_one_or_none()
    if order_id is None:
        raise ValueError("Order not found")

    stmt = (
        select(Refund)
        .join(Payment, Payment.id == Refund.payment_id)
        .where(
            Refund.order_id == order_id,
            Payment.order_id == order_id,
            Refund.is_orphaned_capture_refund.is_(False),
        )
    )
    if status:
        stmt = stmt.where(Refund.status == status)

    stmt = apply_sorting(stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


def list_seller_order_refunds(
    db: Session,
    *,
    business_id: uuid.UUID,
    seller_order_id: uuid.UUID,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    """Read-only refund history scoped to a single seller's own marketplace SellerOrder."""
    so_row = db.execute(
        select(SellerOrder.id, SellerOrder.marketplace_order_id)
        .join(Order, Order.id == SellerOrder.marketplace_order_id)
        .where(
            SellerOrder.id == seller_order_id,
            SellerOrder.business_id == business_id,
            Order.business_id.is_(None),
        )
    ).one_or_none()
    if so_row is None:
        raise ValueError("Seller order not found")

    stmt = (
        select(Refund)
        .join(Payment, Payment.id == Refund.payment_id)
        .where(
            Refund.seller_order_id == so_row.id,
            Refund.order_id == so_row.marketplace_order_id,
            Refund.is_orphaned_capture_refund.is_(False),
        )
    )
    if status:
        stmt = stmt.where(Refund.status == status)

    stmt = apply_sorting(stmt, Refund, REFUND_SORT_COLUMNS, sort_by, sort_order)
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


# =====================================================================
# ORPHANED CAPTURE REFUNDS (OPTION B)
# =====================================================================


def _validate_gateway_payment_for_orphaned_refund(
    gateway_payment: dict | None,
    *,
    expected_gateway_payment_id: str,
    expected_provider_order_id: str,
    expected_captured_amount: Decimal,
    expected_currency: str,
) -> Decimal:
    """
    Validate live Razorpay payment state before creating an orphaned capture refund,
    returning the remaining refundable gateway amount in Decimal currency units.
    """
    if not isinstance(gateway_payment, dict):
        raise GatewayPaymentNotCapturedError("Invalid gateway payment response")

    gw_id = (gateway_payment.get("id") or "").strip()
    if gw_id != expected_gateway_payment_id:
        raise GatewayPaymentMismatchError("Gateway payment ID mismatch")

    gw_order_id = (gateway_payment.get("order_id") or "").strip()
    if gw_order_id != expected_provider_order_id:
        raise GatewayPaymentMismatchError(
            "Gateway payment does not belong to expected Razorpay order"
        )

    gw_currency = (gateway_payment.get("currency") or "").strip().upper()
    if gw_currency != expected_currency.upper():
        raise GatewayPaymentMismatchError("Gateway payment currency mismatch")

    gw_status = (gateway_payment.get("status") or "").strip().lower()
    if gw_status == "refunded":
        raise GatewayPaymentNotCapturedError(
            "Gateway payment has already been fully refunded"
        )
    if gw_status != "captured" or gateway_payment.get("captured") is False:
        raise GatewayPaymentNotCapturedError(
            f"Gateway payment status is '{gw_status or None}', expected 'captured'"
        )

    raw_amount = gateway_payment.get("amount")
    if raw_amount is None or isinstance(raw_amount, bool) or not isinstance(raw_amount, int):
        raise GatewayPaymentMismatchError("Gateway payment amount missing or invalid")

    expected_paise = int(
        (expected_captured_amount * Decimal("100")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if raw_amount != expected_paise:
        raise GatewayPaymentMismatchError("Gateway payment amount mismatch")

    raw_refunded = gateway_payment.get("amount_refunded")
    if raw_refunded is None:
        refunded_paise = 0
    elif isinstance(raw_refunded, bool) or not isinstance(raw_refunded, int):
        raise GatewayPaymentNotCapturedError("Invalid gateway amount_refunded value")
    else:
        refunded_paise = raw_refunded

    if refunded_paise < 0 or refunded_paise > expected_paise:
        raise GatewayPaymentNotCapturedError("Invalid gateway amount_refunded balance")

    remaining = (
        (Decimal(expected_paise) - Decimal(refunded_paise)) / Decimal("100")
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if remaining <= Decimal("0.00"):
        raise GatewayPaymentNotCapturedError(
            "Gateway payment has no remaining refundable balance"
        )
    return remaining


def initiate_orphaned_capture_refund(
    db: Session,
    *,
    conflict_id: uuid.UUID,
    actor_user: User | None,
    amount: Decimal | None = None,
    reason: str | None = None,
    resolution_notes: str | None = None,
    speed_requested: str = "normal",
    expected_payment_id: uuid.UUID | None = None,
    expected_order_id: uuid.UUID | None = None,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None = None,
) -> Refund:
    """
    Safely initiate and dispatch an admin-only Option B refund for an open
    PaymentCaptureConflict using the exact captured conflict.gateway_payment_id.

    Follows the canonical lock order:
      Order -> SellerOrder (id ASC) -> Return (id ASC) -> Payment (id ASC)
      -> PaymentCaptureConflict (id ASC) -> Refund (id ASC),
    committing the 'processing' Refund BEFORE calling Razorpay outside DB locks.
    Only confirmed gateway processed outcomes transition conflict to 'refunded'.
    """
    admin = _require_marketplace_admin(actor_user)

    if speed_requested not in {"normal", "optimum"}:
        raise ValueError("Invalid refund speed requested")

    quant_requested: Decimal | None = None
    if amount is not None:
        quant_requested = _require_decimal(amount, "amount").quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if quant_requested <= Decimal("0.00"):
            raise ValueError("Refund amount must be positive")

    # ------------------------------------------------------------------
    # Phase 1: Unlocked hint read + close read snapshot before Razorpay
    # ------------------------------------------------------------------
    hint = db.execute(
        select(
            PaymentCaptureConflict.id.label("conflict_id"),
            PaymentCaptureConflict.payment_id,
            PaymentCaptureConflict.order_id,
            PaymentCaptureConflict.provider.label("conflict_provider"),
            PaymentCaptureConflict.provider_order_id.label("conflict_provider_order_id"),
            PaymentCaptureConflict.gateway_payment_id,
            PaymentCaptureConflict.captured_amount,
            PaymentCaptureConflict.currency.label("conflict_currency"),
            PaymentCaptureConflict.status.label("conflict_status"),
            Payment.provider.label("payment_provider"),
            Payment.provider_order_id.label("payment_provider_order_id"),
            Payment.currency.label("payment_currency"),
            Order.currency.label("order_currency"),
        )
        .join(Payment, Payment.id == PaymentCaptureConflict.payment_id)
        .join(Order, Order.id == PaymentCaptureConflict.order_id)
        .where(PaymentCaptureConflict.id == conflict_id)
    ).one_or_none()
    db.rollback()

    if hint is None:
        raise CaptureConflictNotFoundError("Payment capture conflict not found")

    if expected_payment_id is not None and hint.payment_id != expected_payment_id:
        raise RecoveryEligibilityError("Conflict does not belong to the requested payment")
    if expected_order_id is not None and hint.order_id != expected_order_id:
        raise RecoveryEligibilityError("Conflict does not belong to the requested order")

    if hint.conflict_status != "open":
        raise CaptureConflictAlreadyResolvedError(
            f"Capture conflict is already resolved with status '{hint.conflict_status}'"
        )

    if (
        (hint.conflict_provider or "").strip().lower() != "razorpay"
        or (hint.payment_provider or "").strip().lower() != "razorpay"
    ):
        raise GatewayPaymentMismatchError("Unsupported provider for orphaned capture refund")

    gateway_payment_id = (hint.gateway_payment_id or "").strip()
    if not gateway_payment_id:
        raise GatewayPaymentMismatchError("Captured gateway payment ID is missing")

    expected_provider_order_id = (hint.payment_provider_order_id or "").strip()
    conflict_provider_order_id = (hint.conflict_provider_order_id or "").strip()
    if not expected_provider_order_id:
        raise GatewayPaymentMismatchError("Original provider order ID is missing")
    if conflict_provider_order_id and conflict_provider_order_id != expected_provider_order_id:
        raise GatewayPaymentMismatchError("Conflict provider order ID mismatch")

    expected_captured_amount = Decimal(str(hint.captured_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if expected_captured_amount <= Decimal("0.00"):
        raise GatewayPaymentMismatchError("Captured conflict amount must be positive")

    expected_currency = (hint.conflict_currency or "").strip().upper()
    if (
        not expected_currency
        or (hint.payment_currency or "").strip().upper() != expected_currency
        or (hint.order_currency or "").strip().upper() != expected_currency
    ):
        raise GatewayPaymentMismatchError("Conflict currency mismatch")

    if quant_requested is not None and quant_requested > expected_captured_amount:
        raise ValueError("Refund amount exceeds captured payment balance")

    hint_order_id = hint.order_id
    hint_payment_id = hint.payment_id

    # ------------------------------------------------------------------
    # Phase 2: External gateway verification OUTSIDE DB locks
    # ------------------------------------------------------------------
    gateway_payment = fetch_razorpay_payment(gateway_payment_id)
    gateway_remaining = _validate_gateway_payment_for_orphaned_refund(
        gateway_payment,
        expected_gateway_payment_id=gateway_payment_id,
        expected_provider_order_id=expected_provider_order_id,
        expected_captured_amount=expected_captured_amount,
        expected_currency=expected_currency,
    )

    # ------------------------------------------------------------------
    # Phase 3 (TX1): Canonical locks, revalidate, persist 'processing' Refund
    # ------------------------------------------------------------------
    try:
        order, _, _, payment, locked_conflicts, _ = (
            _lock_refund_hierarchy_with_conflicts(
                db,
                order_id=hint_order_id,
                return_id=None,
                payment_id=hint_payment_id,
                refund_id=None,
                business_id=None,
                lock_capture_conflicts=True,
            )
        )
        if order is None:
            raise ValueError("Associated order not found")
        if order.business_id is not None:
            raise ValueError("Only marketplace orders are eligible for orphaned capture refunds")
        if payment is None or payment.order_id != order.id:
            raise ValueError("Associated payment not found")

        conflict = next((c for c in locked_conflicts if c.id == conflict_id), None)
        if conflict is None or conflict.payment_id != payment.id or conflict.order_id != order.id:
            raise CaptureConflictNotFoundError("Payment capture conflict not found")

        # Lock existing Refund rows strictly after PaymentCaptureConflict (id ASC)
        order_refunds = (
            db.execute(
                select(Refund)
                .where(Refund.order_id == order.id)
                .order_by(Refund.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )

        if conflict.status != "open":
            raise CaptureConflictAlreadyResolvedError(
                f"Capture conflict is already resolved with status '{conflict.status}'"
            )
        if conflict.recovery_refund_id is not None:
            raise ValueError("Capture conflict is already linked to a recovery refund")

        live_gpid = (conflict.gateway_payment_id or "").strip()
        live_currency = (conflict.currency or "").strip().upper()
        live_captured = Decimal(str(conflict.captured_amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        live_provider_order_id = (payment.provider_order_id or "").strip()

        if (
            live_gpid != gateway_payment_id
            or (conflict.provider or "").strip().lower() != "razorpay"
            or (payment.provider or "").strip().lower() != "razorpay"
            or not live_provider_order_id
            or (
                conflict.provider_order_id
                and conflict.provider_order_id.strip() != live_provider_order_id
            )
        ):
            raise GatewayPaymentMismatchError("Conflict provider identifiers mismatch under lock")

        if (
            live_captured <= Decimal("0.00")
            or live_currency != expected_currency
            or (payment.currency or "").strip().upper() != live_currency
            or (order.currency or "").strip().upper() != live_currency
        ):
            raise GatewayPaymentMismatchError("Conflict currency or amount mismatch under lock")

        if order.payment_status != "unpaid":
            raise ValueError("Cannot create orphaned capture refund for an already paid order")

        if payment.status != "failed":
            raise RecoveryEligibilityError(
                f"Original payment must remain 'failed' for orphaned refund, got '{payment.status}'"
            )

        # Reject if any competing captured/refunded Payment exists on parent order
        competing_captured = db.execute(
            select(Payment.id)
            .where(
                Payment.order_id == order.id,
                Payment.id != payment.id,
                Payment.status.in_(("captured", "partially_refunded", "refunded")),
            )
            .limit(1)
        ).scalar_one_or_none()
        if competing_captured is not None:
            raise CompetingPaymentError(
                "Another payment on this order is already captured or refunded"
            )

        # Reject if captured gateway payment ID belongs to another local Payment
        other_owner = db.execute(
            select(Payment.id)
            .where(
                Payment.provider == payment.provider,
                Payment.provider_payment_id == gateway_payment_id,
                Payment.id != payment.id,
            )
            .limit(1)
        ).scalar_one_or_none()
        if other_owner is not None:
            raise DuplicateGatewayPaymentOwnershipError(
                "Captured gateway payment ID is already associated with another payment"
            )

        # Prevent duplicate orphaned refund creation or interference from ordinary refunds
        for existing_ref in order_refunds:
            if not existing_ref.is_orphaned_capture_refund and existing_ref.status in {
                "pending",
                "processing",
                "processed",
            }:
                raise ValueError("An existing non-orphaned refund blocks orphaned capture refund")
            if (
                existing_ref.is_orphaned_capture_refund
                and existing_ref.payment_id == payment.id
                and (existing_ref.provider_payment_id or "").strip() == gateway_payment_id
                and existing_ref.status in {"pending", "processing", "processed"}
            ):
                raise ValueError(
                    "An orphaned capture refund has already been initiated for this conflict"
                )

        remaining_refundable = min(live_captured, gateway_remaining)
        refund_amount = (
            remaining_refundable if quant_requested is None else quant_requested
        )
        if refund_amount <= Decimal("0.00"):
            raise ValueError("Refund amount must be positive")
        if refund_amount > remaining_refundable:
            raise ValueError("Refund amount exceeds remaining refundable captured balance")

        clean_reason = (reason or resolution_notes or "").strip() or (
            f"Orphaned capture refund for conflict {conflict.id}"
        )
        clean_notes = (resolution_notes or reason or "").strip() or clean_reason

        refund = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=None,
            return_id=None,
            refund_number=generate_refund_number(),
            provider="razorpay",
            provider_payment_id=gateway_payment_id,
            amount=refund_amount,
            commissionable_refund_amount=Decimal("0.00"),
            currency=live_currency,
            status="processing",
            speed_requested=speed_requested,
            reason=clean_reason,
            initiated_by_user_id=admin.id,
            refund_type="orphaned_capture",
            is_orphaned_capture_refund=True,
        )
        db.add(refund)

        # Record authorizing admin metadata while strictly keeping conflict 'open' until processed
        conflict.resolved_by_user_id = admin.id
        conflict.resolution_notes = clean_notes

        amount_in_paise = int(
            (refund_amount * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        refund_number = refund.refund_number
        db.commit()
        db.refresh(refund)
        refund_id = refund.id
    except Exception:
        db.rollback()
        raise

    # ------------------------------------------------------------------
    # Phase 4: Submit refund to Razorpay OUTSIDE DB locks & converge
    # ------------------------------------------------------------------
    return _dispatch_razorpay_refund_and_converge(
        db,
        refund_id=refund_id,
        order_id=hint_order_id,
        return_id=None,
        payment_id=hint_payment_id,
        business_id=None,
        gateway_payment_id=gateway_payment_id,
        expected_currency=live_currency,
        amount_in_paise=amount_in_paise,
        refund_number=refund_number,
        speed_requested=speed_requested,
        require_marketplace=False,
        preserve_processing_on_timeout=True,
        lock_capture_conflicts=True,
        on_before_commit=on_before_commit,
    )


def submit_orphaned_capture_refund(
    db: Session,
    *,
    refund_id: uuid.UUID,
    actor_user: User | None,
) -> Refund:
    """Admin-only submission for a still-pending orphaned capture refund draft."""
    _require_marketplace_admin(actor_user)
    return _submit_refund_core(
        db,
        refund_id=refund_id,
        business_id=None,
        require_marketplace=False,
        require_orphaned=True,
        preserve_processing_on_timeout=True,
    )


def sync_orphaned_capture_refund(
    db: Session,
    *,
    refund_id: uuid.UUID,
    actor_user: User | None,
    on_before_commit: Callable[[Session, dict[str, Any]], None] | None = None,
) -> Refund:
    """Admin-only status sync / missing-refund-ID recovery for an orphaned capture refund."""
    _require_marketplace_admin(actor_user)
    return _sync_refund_status_core(
        db,
        refund_id=refund_id,
        business_id=None,
        require_marketplace=False,
        require_orphaned=True,
        on_before_commit=on_before_commit,
    )
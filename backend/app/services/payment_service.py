from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
from typing import Callable
import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.metrics import payments_captured_total
from app.models.business import Business
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.payment_recovery_window import PaymentRecoveryWindow
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.user import User
from app.services.business_notifications import (
    notify_payment_captured_in_tx,
    notify_payment_failed_in_tx,
)
from app.services.commission_service import (
    allocate_gateway_fee_deterministically,
    snapshot_seller_order_commission,
)
from app.services.inventory_reservation_service import (
    ensure_reservations_for_marketplace_order,
    release_reservations_for_marketplace_order,
    revalidate_and_reactivate_reservations_for_recovery,
)
from app.services.ledger_service import post_seller_order_capture_entries
from app.services.marketplace_order_service import recalculate_marketplace_order_status
from app.services.order_payment_service import recalculate_order_payment_status
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)
from app.services.payment_gateway import (
    fetch_razorpay_payment,
    get_razorpay_client,
    verify_razorpay_signature,
)
from app.services.reconciliation_log_service import create_reconciliation_log

logger = logging.getLogger(__name__)

MONEY_QUANT = Decimal("0.01")
CAPTURE_CONFLICT_SOURCES = {"webhook", "reconciliation", "verification"}
_SAFE_GATEWAY_CAPTURE_KEYS = (
    "id",
    "entity",
    "amount",
    "currency",
    "status",
    "order_id",
    "method",
    "captured",
    "fee",
    "tax",
    "amount_refunded",
    "refund_status",
    "acquirer_data",
    "error_code",
    "error_description",
    "error_reason",
    "created_at",
)


def _sanitize_gateway_capture_payload(payload: dict | None) -> dict | None:
    """Keep only non-sensitive payment capture attributes for conflict auditing."""
    if not isinstance(payload, dict):
        return None
    sanitized = {k: payload[k] for k in _SAFE_GATEWAY_CAPTURE_KEYS if k in payload}
    return sanitized or None


class PaymentCaptureConflictError(ValueError):
    """Raised when gateway reports capture for a locally failed/ineligible payment."""

    def __init__(
        self,
        message: str,
        *,
        payment_id: uuid.UUID,
        provider: str,
        previous_status: str,
        gateway_status: str | None = "captured",
        order_id: uuid.UUID | None = None,
        provider_order_id: str | None = None,
        gateway_payment_id: str | None = None,
        captured_amount: Decimal | None = None,
        currency: str | None = None,
        gateway_response: dict | None = None,
        detected_via: str = "webhook",
    ) -> None:
        super().__init__(message)
        self.payment_id = payment_id
        self.order_id = order_id
        self.provider = provider
        self.provider_order_id = provider_order_id
        self.gateway_payment_id = gateway_payment_id
        self.captured_amount = captured_amount
        self.currency = currency
        self.gateway_response = _sanitize_gateway_capture_payload(gateway_response)
        self.previous_status = previous_status
        self.gateway_status = gateway_status or "captured"
        self.detected_via = detected_via


class RecoveryEligibilityError(ValueError):
    """Base domain error when an orphaned capture conflict cannot be safely recovered."""


class CaptureConflictNotFoundError(RecoveryEligibilityError):
    """Raised when the target PaymentCaptureConflict record does not exist."""


class CaptureConflictAlreadyResolvedError(RecoveryEligibilityError):
    """Raised when the conflict is already resolved in a non-recoverable state."""


class GatewayPaymentNotCapturedError(RecoveryEligibilityError):
    """Raised when the gateway reports payment is not captured or is refunded."""


class GatewayPaymentMismatchError(RecoveryEligibilityError):
    """Raised when gateway order ID, payment ID, provider, amount, or currency mismatches."""


class CompetingPaymentError(RecoveryEligibilityError):
    """Raised when another payment attempt makes recovering the order unsafe."""


class InvalidRecoveryOrderStateError(RecoveryEligibilityError):
    """Raised when the parent Order, SellerOrders, or financial records block recovery."""


class ReservationRecoveryError(RecoveryEligibilityError):
    """Raised when item reservations are expired, consumed, missing, or invalid."""


class InsufficientRecoveryInventoryError(RecoveryEligibilityError):
    """Raised when on-hand available stock is insufficient to re-reserve the order."""


class DuplicateGatewayPaymentOwnershipError(RecoveryEligibilityError):
    """Raised when the captured gateway payment ID belongs to a different local Payment."""


def _require_recovery_marketplace_admin(actor_user: User | None) -> User:
    if (
        actor_user is None
        or not getattr(actor_user, "is_active", False)
        or "MARKETPLACE_ADMIN" not in actor_user.role_names
    ):
        raise PermissionError(
            "Only active MARKETPLACE_ADMIN can recover orphaned capture conflicts"
        )
    return actor_user


def record_payment_capture_conflict_locked(
    db: Session,
    *,
    order: Order,
    payment: Payment,
    gateway_payment_id: str,
    captured_amount: Decimal,
    currency: str,
    provider: str = "razorpay",
    provider_order_id: str | None = None,
    gateway_response: dict | None = None,
    detected_via: str = "webhook",
) -> PaymentCaptureConflict:
    """
    Idempotently record or return an existing PaymentCaptureConflict while caller
    already holds Order -> SellerOrder (id ASC) -> Payment (id ASC) locks.

    Locks PaymentCaptureConflict (id ASC) in canonical order, validates financial/provider
    identifiers, and never reopens or overwrites 'recovered'/'refunded' conflicts.
    """
    clean_provider = (provider or "").strip().lower()
    clean_gpid = (gateway_payment_id or "").strip()
    clean_currency = (currency or "").strip().upper()
    clean_via = (detected_via or "").strip().lower()

    if not clean_gpid or len(clean_gpid) > 255:
        raise ValueError("Invalid gateway payment ID for capture conflict")
    if clean_provider != (payment.provider or "").strip().lower():
        raise ValueError("Conflict provider mismatch")
    if clean_via not in CAPTURE_CONFLICT_SOURCES:
        raise ValueError("Invalid capture conflict detection source")
    if payment.order_id != order.id:
        raise ValueError("Payment does not belong to parent order")

    clean_provider_oid = (
        provider_order_id.strip() if isinstance(provider_order_id, str) and provider_order_id.strip() else payment.provider_order_id
    )
    if (
        provider_order_id is not None
        and payment.provider_order_id
        and clean_provider_oid != payment.provider_order_id
    ):
        raise ValueError("Razorpay order ID mismatch")

    quant_amount = Decimal(str(captured_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if quant_amount <= Decimal("0.00"):
        raise ValueError("Captured conflict amount must be positive")
    payment_amount = Decimal(str(payment.amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if quant_amount != payment_amount:
        raise ValueError("Payment amount mismatch")
    if clean_currency != (payment.currency or "").strip().upper():
        raise ValueError("Payment currency mismatch")

    # Prevent associating a gateway payment ID that already belongs to another local Payment.
    other_payment_owner = db.execute(
        select(Payment.id)
        .where(
            Payment.provider == payment.provider,
            Payment.provider_payment_id == clean_gpid,
            Payment.id != payment.id,
        )
        .limit(1)
    ).scalar_one_or_none()
    if other_payment_owner is not None:
        raise ValueError("Gateway payment ID belongs to another payment")

    # Acquire canonical PaymentCaptureConflict lock after Payment lock.
    existing_conflicts = (
        db.execute(
            select(PaymentCaptureConflict)
            .where(PaymentCaptureConflict.payment_id == payment.id)
            .order_by(PaymentCaptureConflict.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    existing = next(
        (c for c in existing_conflicts if c.gateway_payment_id == clean_gpid),
        None,
    )
    if existing is not None:
        return existing

    if payment.status != "failed":
        raise ValueError(
            f"Capture conflict can only be recorded for failed payments, not '{payment.status}'"
        )

    sanitized_response = _sanitize_gateway_capture_payload(gateway_response)
    dialect = db.get_bind().dialect.name
    values = {
        "id": uuid.uuid4(),
        "payment_id": payment.id,
        "order_id": order.id,
        "provider": clean_provider,
        "provider_order_id": clean_provider_oid,
        "gateway_payment_id": clean_gpid,
        "captured_amount": quant_amount,
        "currency": clean_currency,
        "detected_via": clean_via,
        "gateway_response": sanitized_response,
        "status": "open",
    }

    if dialect == "postgresql":
        stmt = (
            pg_insert(PaymentCaptureConflict)
            .values(**values)
            .on_conflict_do_nothing(
                constraint="uq_capture_conflict_payment_gateway_pid"
            )
        )
    elif dialect == "sqlite":
        stmt = (
            sqlite_insert(PaymentCaptureConflict)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["payment_id", "gateway_payment_id"]
            )
        )
    else:
        raise RuntimeError(f"Unsupported database dialect: {dialect}")

    db.execute(stmt)
    db.flush()

    return (
        db.execute(
            select(PaymentCaptureConflict)
            .where(
                PaymentCaptureConflict.payment_id == payment.id,
                PaymentCaptureConflict.gateway_payment_id == clean_gpid,
            )
            .execution_options(populate_existing=True)
        )
        .scalar_one()
    )


def record_payment_capture_conflict(
    db: Session,
    *,
    payment_id: uuid.UUID,
    gateway_payment_id: str,
    captured_amount: Decimal,
    currency: str,
    provider: str = "razorpay",
    provider_order_id: str | None = None,
    gateway_response: dict | None = None,
    detected_via: str = "webhook",
    commit: bool = True,
) -> PaymentCaptureConflict:
    """
    Canonically lock Order -> SellerOrder (id ASC) -> Payment (id ASC) -> PaymentCaptureConflict (id ASC)
    and idempotently persist an orphaned capture conflict.
    """
    payment_hint = db.execute(
        select(Payment.id, Payment.order_id).where(Payment.id == payment_id)
    ).one_or_none()
    if payment_hint is None:
        raise ValueError("Payment record not found")

    hint_order_id = payment_hint.order_id
    db.rollback()

    try:
        order = db.execute(
            select(Order)
            .where(Order.id == hint_order_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if order is None:
            raise ValueError("Associated order not found")

        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        payment = db.execute(
            select(Payment)
            .where(Payment.id == payment_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if payment is None:
            raise ValueError("Payment record not found")

        conflict = record_payment_capture_conflict_locked(
            db,
            order=order,
            payment=payment,
            gateway_payment_id=gateway_payment_id,
            captured_amount=captured_amount,
            currency=currency,
            provider=provider,
            provider_order_id=provider_order_id,
            gateway_response=gateway_response,
            detected_via=detected_via,
        )
        if commit:
            db.commit()
            db.refresh(conflict)
        return conflict
    except Exception:
        if commit:
            db.rollback()
        raise

PAYMENT_SORT_COLUMNS = {
    "created_at": Payment.created_at,
    "amount": Payment.amount,
    "status": Payment.status,
}


def generate_payment_number() -> str:
    return f"PAY-{uuid.uuid4().hex[:12].upper()}"


def _extract_gateway_fee_decimal(gateway_payment: dict) -> Decimal:
    """Convert Razorpay integer paise fee (if present) into Decimal currency units."""
    raw_fee = gateway_payment.get("fee")
    if raw_fee is None:
        return Decimal("0.00")
    fee_decimal = (Decimal(str(raw_fee)) / Decimal("100")).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if fee_decimal < Decimal("0.00"):
        raise ValueError("Gateway fee cannot be negative")
    return fee_decimal


def finalize_captured_payment(
    db: Session,
    *,
    order: Order,
    payment: Payment,
    seller_orders: list[SellerOrder],
    gateway_payment_id: str,
    gateway_payment: dict,
    gateway_response_payload: dict | None = None,
    detected_via: str = "webhook",
    allow_failed_recovery: bool = False,
) -> bool:
    """
    Canonical idempotent capture handler shared by:
      - Synchronous payment verification
      - payment.captured webhook processing
      - Payment reconciliation

    Precondition: caller holds FOR UPDATE locks in canonical order:
      Order -> SellerOrders (id ASC) -> Payment.

    Returns True if this call transitioned the payment to captured, False if already captured.
    Does not commit or rollback.
    """
    if payment.status in {"captured", "partially_refunded", "refunded"}:
        if payment.provider_payment_id and payment.provider_payment_id != gateway_payment_id:
            raise ValueError("Another payment has already been captured")
        # Ensure ledger entries and order payment status remain consistent (idempotent no-op).
        if order.business_id is None and seller_orders:
            biz_ids = sorted({so.business_id for so in seller_orders})
            if biz_ids:
                db.execute(
                    select(Business)
                    .where(Business.id.in_(biz_ids))
                    .order_by(Business.id.asc())
                    .execution_options(populate_existing=True)
                    .with_for_update()
                ).scalars().all()
            for so in sorted(seller_orders, key=lambda s: s.id):
                snapshot_seller_order_commission(db, so)
                post_seller_order_capture_entries(
                    db,
                    seller_order=so,
                    payment=payment,
                    gateway_fee=Decimal(str(so.gateway_fee_amount)),
                )
        recalculate_order_payment_status(db, order)
        return False

    raw_amt = gateway_payment.get("amount")
    conflict_amount = (
        (Decimal(str(raw_amt)) / Decimal("100")).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        if raw_amt is not None
        else Decimal(str(payment.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    )
    conflict_currency = (
        (gateway_payment.get("currency") or payment.currency or "INR").strip().upper()
    )

    if payment.status == "failed" and not allow_failed_recovery:
        raise PaymentCaptureConflictError(
            "Cannot capture payment in failed status; manual reconciliation required",
            payment_id=payment.id,
            order_id=order.id,
            provider=payment.provider,
            provider_order_id=payment.provider_order_id,
            gateway_payment_id=gateway_payment_id,
            captured_amount=conflict_amount,
            currency=conflict_currency,
            gateway_response=gateway_payment,
            previous_status=payment.status,
            gateway_status=gateway_payment.get("status") or "captured",
            detected_via=detected_via,
        )

    if not allow_failed_recovery and payment.status not in {"pending", "initiated", "authorized"}:
        raise PaymentCaptureConflictError(
            f"Cannot capture payment with status {payment.status}",
            payment_id=payment.id,
            order_id=order.id,
            provider=payment.provider,
            provider_order_id=payment.provider_order_id,
            gateway_payment_id=gateway_payment_id,
            captured_amount=conflict_amount,
            currency=conflict_currency,
            gateway_response=gateway_payment,
            previous_status=payment.status,
            gateway_status=gateway_payment.get("status") or "captured",
            detected_via=detected_via,
        )

    if allow_failed_recovery and payment.status != "failed":
        raise RecoveryEligibilityError(
            f"Failed recovery requires payment in 'failed' status, got '{payment.status}'"
        )

    if order.payment_status == "paid":
        raise ValueError("Order has already been paid by another payment")

    if order.status in {"cancelled", "shipped", "delivered"}:
        raise ValueError("Order is no longer eligible for payment confirmation")

    payment.provider_payment_id = gateway_payment_id
    payment.payment_method = gateway_payment.get("method")
    payment.status = "captured"
    payment.failure_reason = None
    if gateway_response_payload is not None:
        payment.gateway_response = gateway_response_payload
    else:
        payment.gateway_response = {
            "status": gateway_payment.get("status"),
            "method": gateway_payment.get("method"),
            "captured": gateway_payment.get("captured"),
        }

    db.flush()
    if (
        order.refund_status == "none"
        and order.payment_status == "unpaid"
        and Decimal(str(payment.amount)) >= Decimal(str(order.total_amount))
    ):
        order.payment_status = "paid"
    else:
        recalculate_order_payment_status(db, order)

    # For marketplace orders (order.business_id is None), snapshot commissions,
    # allocate actual captured gateway fees, and post immutable seller ledger entries.
    if order.business_id is None and seller_orders:
        ordered_sos = sorted(seller_orders, key=lambda s: s.id)
        # Lock all affected seller Businesses in ascending ID order prior to ledger writes
        # so multi-seller captures serialize deadlock-free against settlements and one another.
        biz_ids = sorted({so.business_id for so in ordered_sos})
        if biz_ids:
            db.execute(
                select(Business)
                .where(Business.id.in_(biz_ids))
                .order_by(Business.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            ).scalars().all()
        total_gw_fee = _extract_gateway_fee_decimal(gateway_payment)
        fee_allocations = allocate_gateway_fee_deterministically(
            ordered_sos, total_gw_fee
        )
        for so in ordered_sos:
            so.gateway_fee_amount = fee_allocations[so.id]
            snapshot_seller_order_commission(db, so, force_recalculate=True)
            post_seller_order_capture_entries(
                db,
                seller_order=so,
                payment=payment,
                gateway_fee=so.gateway_fee_amount,
            )

    notify_payment_captured_in_tx(db, order, payment)
    payments_captured_total.inc()
    return True


def handle_failed_payment(
    db: Session,
    *,
    order: Order,
    payment: Payment,
    failure_reason: str,
    gateway_payment_id: str | None = None,
    gateway_response: dict | None = None,
) -> bool:
    """
    Canonical handler for payment failure across verification, webhooks, and reconciliation.

    Precondition: caller holds FOR UPDATE locks in canonical order:
      Order -> SellerOrders (id ASC) -> Payment.

    Releases marketplace inventory reservations ONLY if no other valid/active/captured
    payment exists on the order and the order remains unpaid.
    """
    if payment.status in {"captured", "partially_refunded", "refunded"}:
        return False

    # Preserve durable local-closure classification and failure_reason when a delayed
    # gateway payment.failed webhook arrives after order expiry or cancellation.
    has_closure_window = (
        payment.status == "failed"
        and db.execute(
            select(PaymentRecoveryWindow.id)
            .where(PaymentRecoveryWindow.payment_id == payment.id)
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )
    if has_closure_window:
        if gateway_payment_id and not payment.provider_payment_id:
            payment.provider_payment_id = gateway_payment_id
        if gateway_response is not None:
            payment.gateway_response = gateway_response
    else:
        payment.status = "failed"
        if gateway_payment_id:
            payment.provider_payment_id = gateway_payment_id
        payment.failure_reason = failure_reason
        if gateway_response is not None:
            payment.gateway_response = gateway_response

    db.flush()
    recalculate_order_payment_status(db, order)

    if order.business_id is None and order.payment_status == "unpaid":
        other_valid_payment = db.execute(
            select(Payment.id)
            .where(
                Payment.order_id == order.id,
                Payment.id != payment.id,
                Payment.status.in_(
                    (
                        "pending",
                        "initiated",
                        "authorized",
                        "captured",
                        "partially_refunded",
                        "refunded",
                    )
                ),
            )
            .limit(1)
        ).scalar_one_or_none()

        if other_valid_payment is None:
            release_reservations_for_marketplace_order(
                db, order.id, release_status="released"
            )
            if not has_closure_window:
                notify_payment_failed_in_tx(db, order, payment)
    elif order.business_id is not None and order.payment_status == "unpaid" and not has_closure_window:
        other_legacy_payment = db.execute(
            select(Payment.id)
            .where(
                Payment.order_id == order.id,
                Payment.id != payment.id,
                Payment.status.in_(
                    (
                        "pending",
                        "initiated",
                        "authorized",
                        "captured",
                        "partially_refunded",
                        "refunded",
                    )
                ),
            )
            .limit(1)
        ).scalar_one_or_none()
        if other_legacy_payment is None:
            notify_payment_failed_in_tx(db, order, payment)

    return True


def _create_payment_for_locked_order(
    db: Session,
    *,
    order: Order,
    provider: str,
    business_id: uuid.UUID | None,
    store_id: uuid.UUID | None,
) -> Payment:
    if order.status == "cancelled":
        raise ValueError("Cannot pay for a cancelled order")

    if order.status in {"shipped", "delivered"}:
        raise ValueError(
            "Cannot initiate payment for an already shipped order"
        )

    if order.payment_status == "paid":
        raise ValueError("Order has already been paid")

    active_payment = db.execute(
        select(Payment).where(
            Payment.order_id == order.id,
            Payment.status.in_(["pending", "initiated", "authorized"]),
        )
    ).scalar_one_or_none()

    if active_payment:
        raise ValueError("An active payment attempt already exists")

    # If a prior failed attempt released marketplace reservations, re-reserve stock.
    if order.business_id is None:
        ensure_reservations_for_marketplace_order(db, order.id)

    payment = Payment(
        order_id=order.id,
        business_id=business_id,
        store_id=store_id,
        payment_number=generate_payment_number(),
        provider=provider.lower(),
        amount=Decimal(str(order.total_amount)),
        currency=(order.currency or "INR").upper(),
        status="pending",
    )

    db.add(payment)
    db.commit()
    db.refresh(payment)
    return payment


def _create_razorpay_order_for_locked_payment(
    db: Session,
    payment: Payment,
) -> dict:
    order = db.execute(
        select(Order)
        .where(Order.id == payment.order_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if order is None:
        raise ValueError("Associated order not found")

    if order.status == "cancelled":
        raise ValueError("Cannot pay for a cancelled order")

    if order.status in {"shipped", "delivered"}:
        raise ValueError("Cannot initiate payment for an already shipped order")

    if order.payment_status == "paid":
        raise ValueError("Order has already been paid")

    if payment.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment.status != "pending":
        raise ValueError("Only pending payments can be initiated")

    amount_in_paise = int(payment.amount * 100)
    client = get_razorpay_client()

    razorpay_order = client.order.create(
        data={
            "amount": amount_in_paise,
            "currency": payment.currency,
            "receipt": payment.payment_number,
            "notes": {
                "payment_id": str(payment.id),
                "order_id": str(payment.order_id),
            },
        }
    )

    payment.provider_order_id = razorpay_order["id"]
    payment.status = "initiated"
    payment.gateway_response = {
        "razorpay_order_status": razorpay_order["status"],
    }

    db.commit()
    db.refresh(payment)

    return {
        "payment_id": payment.id,
        "payment_number": payment.payment_number,
        "razorpay_key_id": settings.RAZORPAY_KEY_ID,
        "razorpay_order_id": razorpay_order["id"],
        "amount": razorpay_order["amount"],
        "currency": razorpay_order["currency"],
    }


def _verify_payment_core(
    db: Session,
    *,
    payment_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
    business_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> Payment:
    # 1. Read payment identifiers without acquiring row locks.
    stmt = (
        select(
            Payment.id,
            Payment.order_id,
            Payment.provider,
            Payment.provider_order_id,
            Payment.provider_payment_id,
            Payment.status,
            Payment.amount,
            Payment.currency,
        )
        .join(Order, Order.id == Payment.order_id)
        .where(Payment.id == payment_id)
    )
    if business_id is not None:
        stmt = stmt.where(Payment.business_id == business_id)
    if customer_id is not None:
        stmt = stmt.where(Order.customer_id == customer_id)
    if guest_order_number is not None and guest_email is not None:
        stmt = stmt.where(
            Order.order_number == guest_order_number.strip().upper(),
            Order.customer_email == guest_email.strip().lower(),
            Order.customer_id.is_(None),
        )

    payment_hint = db.execute(stmt).one_or_none()

    if not payment_hint:
        raise ValueError("Payment not found")

    if payment_hint.provider != "razorpay":
        raise ValueError("Unsupported payment provider")

    if payment_hint.provider_order_id != razorpay_order_id:
        raise ValueError("Razorpay order ID mismatch")

    if payment_hint.status == "captured":
        if payment_hint.provider_payment_id == razorpay_payment_id:
            return db.get(Payment, payment_hint.id)
        raise ValueError("Another payment has already been captured")

    if payment_hint.status not in {"initiated", "authorized", "failed"}:
        raise ValueError(
            f"Cannot verify payment with status {payment_hint.status}"
        )

    order_id = payment_hint.order_id
    expected_amount = int(payment_hint.amount * 100)
    expected_currency = payment_hint.currency
    expected_order_id = payment_hint.provider_order_id

    # End read transaction before external gateway verification & fetch.
    db.rollback()

    # 2. Verify signature and fetch payment outside DB locks.
    verify_razorpay_signature(
        razorpay_order_id=razorpay_order_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_signature=razorpay_signature,
    )

    gateway_payment = fetch_razorpay_payment(razorpay_payment_id)

    if gateway_payment["order_id"] != expected_order_id:
        raise ValueError("Gateway payment order mismatch")

    if gateway_payment["amount"] != expected_amount:
        raise ValueError("Payment amount mismatch")

    if gateway_payment["currency"] != expected_currency:
        raise ValueError("Payment currency mismatch")

    gateway_status = gateway_payment["status"]

    try:
        # 3. Acquire locks in canonical order: Order -> SellerOrder (id ASC) -> Payment.
        order_stmt = select(Order).where(Order.id == order_id)
        if business_id is not None:
            order_stmt = order_stmt.where(Order.business_id == business_id)
        order = db.execute(
            order_stmt.execution_options(populate_existing=True).with_for_update()
        ).scalar_one_or_none()

        if not order:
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

        pay_stmt = select(Payment).where(Payment.id == payment_id)
        if business_id is not None:
            pay_stmt = pay_stmt.where(Payment.business_id == business_id)
        payment = db.execute(
            pay_stmt.execution_options(populate_existing=True).with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Payment not found")

        if payment.status == "captured":
            if payment.provider_payment_id == razorpay_payment_id:
                db.commit()
                return payment
            raise ValueError("Another payment has already been captured")

        if payment.status not in {"initiated", "authorized", "failed"}:
            raise ValueError(
                f"Cannot verify payment with status {payment.status}"
            )

        is_failed_capture_candidate = (
            payment.status == "failed" and gateway_status == "captured"
        )
        if payment.status == "failed" and not is_failed_capture_candidate:
            raise ValueError(
                f"Cannot verify payment with status {payment.status}"
            )

        if (
            payment.provider_payment_id
            and payment.provider_payment_id != razorpay_payment_id
        ):
            if not is_failed_capture_candidate:
                raise ValueError("Razorpay payment ID mismatch")

            other_owner = db.execute(
                select(Payment.id)
                .where(
                    Payment.provider == payment.provider,
                    Payment.provider_payment_id == razorpay_payment_id,
                    Payment.id != payment.id,
                )
                .limit(1)
            ).scalar_one_or_none()
            if other_owner is not None:
                raise ValueError("Razorpay payment ID mismatch")
        elif is_failed_capture_candidate and not payment.provider_payment_id:
            other_owner = db.execute(
                select(Payment.id)
                .where(
                    Payment.provider == payment.provider,
                    Payment.provider_payment_id == razorpay_payment_id,
                    Payment.id != payment.id,
                )
                .limit(1)
            ).scalar_one_or_none()
            if other_owner is not None:
                raise ValueError("Razorpay payment ID mismatch")

        if not is_failed_capture_candidate:
            if gateway_status == "authorized":
                payment.status = "authorized"
                payment.provider_payment_id = razorpay_payment_id
                db.commit()
                db.refresh(payment)
                return payment

            if gateway_status != "captured":
                handle_failed_payment(
                    db,
                    order=order,
                    payment=payment,
                    failure_reason=(
                        gateway_payment.get("error_description")
                        or f"Gateway payment status: {gateway_status}"
                    ),
                    gateway_payment_id=razorpay_payment_id,
                )
                db.commit()
                db.refresh(payment)
                return payment

        newly_captured = finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=razorpay_payment_id,
            gateway_payment=gateway_payment,
            detected_via="verification",
        )

        captured_order_id = str(order.id)
        captured_payment_id = str(payment.id)

        db.commit()
        db.refresh(payment)

        if newly_captured:
            logger.info(
                "Payment captured via verification",
                extra={
                    "business_id": str(business_id) if business_id else None,
                    "order_id": captured_order_id,
                    "payment_id": captured_payment_id,
                    "provider_payment_id": razorpay_payment_id,
                },
            )

        return payment

    except PaymentCaptureConflictError as exc:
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
            db.commit()
        except Exception:
            db.rollback()
            raise
        raise

    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------------------
# Legacy Business-Scoped Payment APIs (preserved for SaaS compatibility)
# ---------------------------------------------------------------------------


def initiate_payment(
    db: Session,
    business_id,
    order_id,
    provider: str,
):
    try:
        order = db.execute(
            select(Order)
            .where(
                Order.id == order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .with_for_update()
        ).scalars().all()

        payment = _create_payment_for_locked_order(
            db,
            order=order,
            provider=provider,
            business_id=order.business_id,
            store_id=order.store_id,
        )

        logger.info(
            "Payment initiated",
            extra={
                "business_id": str(order.business_id),
                "order_id": str(order.id),
                "payment_id": str(payment.id),
                "provider": payment.provider,
                "amount": str(payment.amount),
            },
        )
        return payment
    except Exception:
        db.rollback()
        raise


def create_razorpay_order(
    db: Session,
    payment_id,
    business_id,
):
    try:
        payment = db.execute(
            select(Payment)
            .where(
                Payment.id == payment_id,
                Payment.business_id == business_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

        if not payment:
            raise ValueError("Payment not found")

        return _create_razorpay_order_for_locked_payment(db, payment)
    except Exception:
        db.rollback()
        raise


def verify_payment(
    db: Session,
    business_id,
    payment_id,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
):
    return _verify_payment_core(
        db,
        payment_id=payment_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_order_id=razorpay_order_id,
        razorpay_signature=razorpay_signature,
        business_id=business_id,
    )


def get_business_payments(
    db: Session,
    business_id: uuid.UUID,
    page: int = 1,
    page_size: int = 10,
    status: str | None = None,
    provider: str | None = None,
    order_id: uuid.UUID | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    stmt = select(Payment).where(Payment.business_id == business_id)

    if status:
        stmt = stmt.where(Payment.status == status)

    if provider:
        stmt = stmt.where(Payment.provider == provider)

    if order_id:
        stmt = stmt.where(Payment.order_id == order_id)

    stmt = apply_sorting(
        stmt, Payment, PAYMENT_SORT_COLUMNS, sort_by, sort_order
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    return build_paginated_response(items, total, page, page_size)


# ---------------------------------------------------------------------------
# Marketplace Customer & Guest Payment APIs
# ---------------------------------------------------------------------------


def initiate_marketplace_payment(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
    provider: str = "razorpay",
) -> Payment:
    """Initiate a single marketplace payment covering a parent Order and its SellerOrders."""
    try:
        stmt = select(Order).where(Order.business_id.is_(None))
        if customer_id is not None and order_id is not None:
            stmt = stmt.where(
                Order.id == order_id,
                Order.customer_id == customer_id,
            )
        elif guest_order_number is not None and guest_email is not None:
            stmt = stmt.where(
                Order.order_number == guest_order_number.strip().upper(),
                Order.customer_email == guest_email.strip().lower(),
                Order.customer_id.is_(None),
            )
        else:
            raise ValueError("Order lookup parameters missing")

        order = db.execute(stmt.with_for_update()).scalar_one_or_none()
        if not order:
            raise ValueError("Order not found")

        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .with_for_update()
        ).scalars().all()

        return _create_payment_for_locked_order(
            db,
            order=order,
            provider=provider,
            business_id=None,
            store_id=None,
        )
    except Exception:
        db.rollback()
        raise


class PaymentStateConflictError(ValueError):
    """Raised when payment or reservation state prevents resuming or retrying a payment."""


def _has_valid_unexpired_marketplace_reservations(
    db: Session,
    order_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True iff the marketplace order has active unexpired reservations."""
    from app.models.inventory_reservation import InventoryReservation

    current_now = now or datetime.now(timezone.utc)
    rows = (
        db.execute(
            select(InventoryReservation.status, InventoryReservation.expires_at).where(
                InventoryReservation.marketplace_order_id == order_id
            )
        ).all()
    )
    if not rows:
        return False
    for res_status, exp_at in rows:
        if res_status not in {"reserved", "partially_consumed"}:
            return False
        exp_utc = (
            exp_at.replace(tzinfo=timezone.utc)
            if exp_at.tzinfo is None
            else exp_at.astimezone(timezone.utc)
        )
        if exp_utc <= current_now:
            return False
    return True


def _serialize_razorpay_order_response(
    payment: Payment,
    *,
    razorpay_order_id: str,
    amount_in_paise: int,
    currency: str,
    resumed: bool = False,
) -> dict:
    return {
        "payment_id": payment.id,
        "payment_number": payment.payment_number,
        "razorpay_key_id": settings.RAZORPAY_KEY_ID,
        "razorpay_order_id": razorpay_order_id,
        "amount": amount_in_paise,
        "currency": currency,
        "status": payment.status,
        "resumed": resumed,
    }


def _load_locked_marketplace_order_for_actor(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> Order:
    stmt = select(Order).where(Order.business_id.is_(None))
    if customer_id is not None and order_id is not None:
        stmt = stmt.where(
            Order.id == order_id,
            Order.customer_id == customer_id,
        )
    elif guest_order_number is not None and guest_email is not None:
        stmt = stmt.where(
            Order.order_number == guest_order_number.strip().upper(),
            Order.customer_email == guest_email.strip().lower(),
            Order.customer_id.is_(None),
        )
    else:
        raise ValueError("Order lookup parameters missing")

    order = db.execute(
        stmt.execution_options(populate_existing=True).with_for_update()
    ).scalar_one_or_none()
    if not order:
        raise ValueError("Order not found")

    db.execute(
        select(SellerOrder)
        .where(SellerOrder.marketplace_order_id == order.id)
        .order_by(SellerOrder.id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()
    return order


def resume_or_initiate_marketplace_payment(
    db: Session,
    *,
    order_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
    provider: str = "razorpay",
) -> tuple[Payment, bool]:
    """
    Safely resume an eligible active payment or create a new attempt after failure.

    Returns (payment, resumed_flag). Holds canonical locks Order -> SellerOrder (id ASC)
    -> Payment (id ASC) -> Inventory -> InventoryReservation without calling Razorpay.
    """
    try:
        order = _load_locked_marketplace_order_for_actor(
            db,
            order_id=order_id,
            customer_id=customer_id,
            guest_order_number=guest_order_number,
            guest_email=guest_email,
        )
        if order.status == "cancelled":
            raise ValueError("Cannot pay for a cancelled order")
        if order.status in {"shipped", "delivered"}:
            raise ValueError("Cannot initiate payment for an already shipped order")
        if order.payment_status == "paid":
            raise ValueError("Order has already been paid")

        active_payments = (
            db.execute(
                select(Payment)
                .where(
                    Payment.order_id == order.id,
                    Payment.status.in_(["pending", "initiated", "authorized"]),
                )
                .order_by(Payment.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )
        if active_payments:
            authorized = next(
                (p for p in active_payments if p.status == "authorized"), None
            )
            if authorized is not None:
                raise PaymentStateConflictError(
                    "An authorized payment attempt is already awaiting capture"
                )

            initiated = next(
                (
                    p
                    for p in active_payments
                    if p.status == "initiated" and p.provider_order_id
                ),
                None,
            )
            if initiated is not None:
                if not _has_valid_unexpired_marketplace_reservations(db, order.id):
                    raise PaymentStateConflictError(
                        "Inventory reservations have expired; payment attempt cannot be resumed"
                    )
                return initiated, True

            pending = next((p for p in active_payments if p.status == "pending"), None)
            if pending is not None:
                if not _has_valid_unexpired_marketplace_reservations(db, order.id):
                    ensure_reservations_for_marketplace_order(db, order.id)
                    if not _has_valid_unexpired_marketplace_reservations(db, order.id):
                        raise PaymentStateConflictError(
                            "Inventory reservations have expired; payment attempt cannot be resumed"
                        )
                    db.commit()
                    db.refresh(pending)
                return pending, True

        # No resumable active payment exists: re-reserve released stock and create a new attempt.
        payment = _create_payment_for_locked_order(
            db,
            order=order,
            provider=provider,
            business_id=None,
            store_id=None,
        )
        return payment, False
    except Exception:
        db.rollback()
        raise


def create_marketplace_razorpay_order(
    db: Session,
    *,
    payment_id: uuid.UUID,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> dict:
    """
    Create or safely resume a Razorpay order for a marketplace Payment.

    Performs the external Razorpay API call strictly outside database transactions and row locks,
    then reacquires canonical Order -> SellerOrder (id ASC) -> Payment (id ASC) locks and revalidates.
    """
    # Phase 1: validate & lock in canonical order without calling Razorpay.
    try:
        hint_stmt = (
            select(Payment.id, Payment.order_id)
            .join(Order, Order.id == Payment.order_id)
            .where(
                Payment.id == payment_id,
                Order.business_id.is_(None),
            )
        )
        if customer_id is not None:
            hint_stmt = hint_stmt.where(Order.customer_id == customer_id)
        elif guest_order_number is not None and guest_email is not None:
            hint_stmt = hint_stmt.where(
                Order.order_number == guest_order_number.strip().upper(),
                Order.customer_email == guest_email.strip().lower(),
                Order.customer_id.is_(None),
            )
        else:
            raise ValueError("Authorization context missing")

        hint = db.execute(hint_stmt).one_or_none()
        if not hint:
            raise ValueError("Payment not found")

        order = _load_locked_marketplace_order_for_actor(
            db,
            order_id=hint.order_id if customer_id is not None else None,
            customer_id=customer_id,
            guest_order_number=guest_order_number,
            guest_email=guest_email,
        )
        payment = db.execute(
            select(Payment)
            .where(Payment.id == payment_id, Payment.order_id == order.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not payment:
            raise ValueError("Payment not found")

        if order.status == "cancelled":
            raise ValueError("Cannot pay for a cancelled order")
        if order.status in {"shipped", "delivered"}:
            raise ValueError("Cannot initiate payment for an already shipped order")
        if order.payment_status == "paid":
            raise ValueError("Order has already been paid")
        if payment.provider != "razorpay":
            raise ValueError("Unsupported payment provider")

        # Safely resume an already-initiated valid payment without creating a duplicate Razorpay order.
        if payment.status == "initiated" and payment.provider_order_id:
            if not _has_valid_unexpired_marketplace_reservations(db, order.id):
                raise PaymentStateConflictError(
                    "Inventory reservations have expired; payment attempt cannot be resumed"
                )
            resumed_payload = _serialize_razorpay_order_response(
                payment,
                razorpay_order_id=payment.provider_order_id,
                amount_in_paise=int(payment.amount * 100),
                currency=payment.currency,
                resumed=True,
            )
            db.rollback()
            return resumed_payload

        if payment.status != "pending":
            raise ValueError("Only pending payments can be initiated")

        if not _has_valid_unexpired_marketplace_reservations(db, order.id):
            raise PaymentStateConflictError(
                "Inventory reservations have expired; payment attempt cannot be initiated"
            )

        payment_number = payment.payment_number
        order_id = payment.order_id
        amount_in_paise = int(payment.amount * 100)
        currency = payment.currency
        db.rollback()
    except Exception:
        db.rollback()
        raise

    # Phase 2: external Razorpay API call outside any DB transaction or row lock.
    client = get_razorpay_client()
    razorpay_order = client.order.create(
        data={
            "amount": amount_in_paise,
            "currency": currency,
            "receipt": payment_number,
            "notes": {
                "payment_id": str(payment_id),
                "order_id": str(order_id),
            },
        }
    )

    # Phase 3: reacquire canonical locks, revalidate, and commit atomically.
    try:
        order = _load_locked_marketplace_order_for_actor(
            db,
            order_id=order_id if customer_id is not None else None,
            customer_id=customer_id,
            guest_order_number=guest_order_number,
            guest_email=guest_email,
        )
        payment = db.execute(
            select(Payment)
            .where(Payment.id == payment_id, Payment.order_id == order.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not payment:
            raise ValueError("Payment not found")

        if payment.status == "initiated" and payment.provider_order_id:
            payload = _serialize_razorpay_order_response(
                payment,
                razorpay_order_id=payment.provider_order_id,
                amount_in_paise=int(payment.amount * 100),
                currency=payment.currency,
                resumed=True,
            )
            db.rollback()
            return payload

        if order.status == "cancelled":
            raise ValueError("Cannot pay for a cancelled order")
        if order.status in {"shipped", "delivered"}:
            raise ValueError("Cannot initiate payment for an already shipped order")
        if order.payment_status == "paid":
            raise ValueError("Order has already been paid")
        if payment.status != "pending":
            raise ValueError("Only pending payments can be initiated")

        payment.provider_order_id = razorpay_order["id"]
        payment.status = "initiated"
        payment.gateway_response = {
            "razorpay_order_status": razorpay_order["status"],
        }
        db.commit()
        db.refresh(payment)

        return _serialize_razorpay_order_response(
            payment,
            razorpay_order_id=razorpay_order["id"],
            amount_in_paise=razorpay_order["amount"],
            currency=razorpay_order["currency"],
            resumed=False,
        )
    except Exception:
        db.rollback()
        raise


def verify_marketplace_payment(
    db: Session,
    *,
    payment_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
    customer_id: uuid.UUID | None = None,
    guest_order_number: str | None = None,
    guest_email: str | None = None,
) -> Payment:
    return _verify_payment_core(
        db,
        payment_id=payment_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_order_id=razorpay_order_id,
        razorpay_signature=razorpay_signature,
        customer_id=customer_id,
        guest_order_number=guest_order_number,
        guest_email=guest_email,
    )


def list_marketplace_order_payments(
    db: Session,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> list[Payment]:
    order = (
        db.query(Order)
        .filter(
            Order.id == order_id,
            Order.customer_id == customer_id,
            Order.business_id.is_(None),
        )
        .first()
    )
    if not order:
        raise ValueError("Order not found")

    return (
        db.execute(
            select(Payment)
            .where(Payment.order_id == order.id)
            .order_by(Payment.created_at.desc(), Payment.id.desc())
        )
        .scalars()
        .all()
    )


def lookup_guest_marketplace_order_payments(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
) -> list[Payment]:
    """Read-only guest payment lookup enforcing Order.customer_id IS NULL and business_id IS NULL."""
    order = (
        db.query(Order)
        .filter(
            Order.order_number == order_number.strip().upper(),
            Order.customer_email == customer_email.strip().lower(),
            Order.business_id.is_(None),
            Order.customer_id.is_(None),
        )
        .first()
    )
    if not order:
        raise ValueError("Order not found")

    return (
        db.execute(
            select(Payment)
            .where(Payment.order_id == order.id)
            .order_by(Payment.created_at.desc(), Payment.id.desc())
        )
        .scalars()
        .all()
    )


def _validate_gateway_capture_for_recovery(
    gateway_payment: dict | None,
    *,
    expected_gateway_payment_id: str,
    expected_provider_order_id: str,
    expected_amount: Decimal,
    expected_currency: str,
) -> dict | None:
    """Validate live Razorpay capture payload outside locks before Option A recovery."""
    if not isinstance(gateway_payment, dict):
        raise GatewayPaymentNotCapturedError("Invalid gateway payment response")

    gw_id = (gateway_payment.get("id") or "").strip()
    if gw_id != expected_gateway_payment_id:
        raise GatewayPaymentMismatchError(
            f"Gateway payment ID mismatch: expected {expected_gateway_payment_id}, got {gw_id or None}"
        )

    gw_status = (gateway_payment.get("status") or "").strip().lower()
    raw_refunded = gateway_payment.get("amount_refunded")
    refunded_nonzero = False
    if raw_refunded is not None:
        if isinstance(raw_refunded, bool):
            raise GatewayPaymentNotCapturedError("Invalid gateway amount_refunded value")
        try:
            refunded_nonzero = Decimal(str(raw_refunded)) != Decimal("0")
        except Exception as exc:
            raise GatewayPaymentNotCapturedError("Invalid gateway amount_refunded value") from exc

    if (
        gw_status == "refunded"
        or refunded_nonzero
        or gateway_payment.get("refund_status") is not None
    ):
        raise GatewayPaymentNotCapturedError(
            "Gateway payment has already been refunded or partially refunded"
        )

    if gw_status != "captured" or gateway_payment.get("captured") is False:
        raise GatewayPaymentNotCapturedError(
            f"Gateway payment status is '{gw_status or None}', expected 'captured'"
        )

    gw_order_id = (gateway_payment.get("order_id") or "").strip()
    if gw_order_id != expected_provider_order_id:
        raise GatewayPaymentMismatchError(
            "Gateway payment does not belong to expected Razorpay order"
        )

    raw_amount = gateway_payment.get("amount")
    if raw_amount is None or isinstance(raw_amount, bool) or not isinstance(raw_amount, int):
        raise GatewayPaymentMismatchError("Gateway payment amount invalid or missing")
    expected_paise = int(
        (expected_amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    if raw_amount != expected_paise:
        raise GatewayPaymentMismatchError("Gateway payment amount mismatch")

    gw_currency = (gateway_payment.get("currency") or "").strip().upper()
    if gw_currency != expected_currency.upper():
        raise GatewayPaymentMismatchError("Gateway payment currency mismatch")

    return _sanitize_gateway_capture_payload(gateway_payment)


def _build_recovery_result(
    *,
    result: str,
    conflict: PaymentCaptureConflict,
    payment: Payment,
    order: Order,
    reactivated_reservations: int,
    ledger_entries_posted: int,
    already_recovered: bool,
) -> dict:
    return {
        "result": result,
        "already_recovered": already_recovered,
        "conflict_id": conflict.id,
        "conflict_status": conflict.status,
        "payment_id": payment.id,
        "order_id": order.id,
        "payment_status": payment.status,
        "order_status": order.status,
        "order_payment_status": order.payment_status,
        "gateway_payment_id": payment.provider_payment_id or conflict.gateway_payment_id,
        "resolved_by_user_id": conflict.resolved_by_user_id,
        "resolved_at": conflict.resolved_at,
        "resolution_notes": conflict.resolution_notes,
        "reactivated_reservations": reactivated_reservations,
        "ledger_entries_posted": ledger_entries_posted,
    }


def _load_locked_recovery_hierarchy(
    db: Session,
    *,
    order_id: uuid.UUID,
    payment_id: uuid.UUID,
    conflict_id: uuid.UUID,
) -> tuple[
    Order,
    list[SellerOrder],
    list[Payment],
    Payment,
    list[PaymentCaptureConflict],
    PaymentCaptureConflict,
]:
    """
    Acquire row locks strictly in canonical Option A hierarchy prefix:
      Order -> SellerOrder (id ASC) -> Payment (id ASC) -> PaymentCaptureConflict (id ASC)
    using populate_existing=True to avoid stale ORM identity-map state.
    """
    order = db.execute(
        select(Order)
        .where(Order.id == order_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if order is None:
        raise InvalidRecoveryOrderStateError("Parent marketplace order not found")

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

    order_payments = (
        db.execute(
            select(Payment)
            .where(Payment.order_id == order.id)
            .order_by(Payment.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    payment = next((p for p in order_payments if p.id == payment_id), None)
    if payment is None:
        raise RecoveryEligibilityError("Associated payment not found for order")

    order_conflicts = (
        db.execute(
            select(PaymentCaptureConflict)
            .where(PaymentCaptureConflict.order_id == order.id)
            .order_by(PaymentCaptureConflict.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    conflict = next((c for c in order_conflicts if c.id == conflict_id), None)
    if conflict is None or conflict.payment_id != payment.id:
        raise CaptureConflictNotFoundError("Payment capture conflict not found for payment and order")

    return order, seller_orders, order_payments, payment, order_conflicts, conflict


def _build_idempotent_recovered_result(
    *,
    conflict: PaymentCaptureConflict,
    payment: Payment,
    order: Order,
) -> dict:
    if (
        payment.status not in {"captured", "partially_refunded", "refunded"}
        or order.payment_status != "paid"
    ):
        raise InvalidRecoveryOrderStateError(
            "Conflict is marked recovered but payment/order state is inconsistent"
        )
    return _build_recovery_result(
        result="already_recovered",
        conflict=conflict,
        payment=payment,
        order=order,
        reactivated_reservations=0,
        ledger_entries_posted=0,
        already_recovered=True,
    )


def recover_payment_capture_conflict(
    db: Session,
    *,
    conflict_id: uuid.UUID,
    actor_user: User | None,
    resolution_notes: str | None = None,
    expected_payment_id: uuid.UUID | None = None,
    expected_order_id: uuid.UUID | None = None,
    now: datetime | None = None,
    on_before_commit: Callable[[Session, dict], None] | None = None,
) -> dict:
    """
    Safely execute Option A recovery for an orphaned capture conflict by verifying the
    live gateway payment outside locks, acquiring canonical DB row locks, revalidating
    all order/payment/reservation/inventory conditions, reactivating released
    reservations, finalizing payment capture + commissions + fees + seller ledger entries,
    and transitioning the conflict to 'recovered' atomically.
    """
    admin = _require_recovery_marketplace_admin(actor_user)

    # ------------------------------------------------------------------
    # Phase 1: Unlocked hint read (no FOR UPDATE) and close read snapshot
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
            Payment.amount.label("payment_amount"),
            Payment.currency.label("payment_currency"),
            Order.total_amount.label("order_total_amount"),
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

    hint_order_id = hint.order_id
    hint_payment_id = hint.payment_id

    if hint.conflict_status == "recovered":
        try:
            order, _, _, payment, _, conflict = _load_locked_recovery_hierarchy(
                db,
                order_id=hint_order_id,
                payment_id=hint_payment_id,
                conflict_id=conflict_id,
            )
            if conflict.status == "recovered":
                result = _build_idempotent_recovered_result(
                    conflict=conflict, payment=payment, order=order
                )
                db.commit()
                return result
            if conflict.status != "open":
                raise CaptureConflictAlreadyResolvedError(
                    f"Capture conflict is already resolved with status '{conflict.status}'"
                )
            db.rollback()
        except Exception:
            db.rollback()
            raise

    if hint.conflict_status != "open":
        raise CaptureConflictAlreadyResolvedError(
            f"Capture conflict is already resolved with status '{hint.conflict_status}'"
        )

    if (
        (hint.conflict_provider or "").strip().lower() != "razorpay"
        or (hint.payment_provider or "").strip().lower() != "razorpay"
    ):
        raise GatewayPaymentMismatchError("Unsupported payment provider for conflict recovery")

    gateway_payment_id = (hint.gateway_payment_id or "").strip()
    if not gateway_payment_id:
        raise GatewayPaymentMismatchError("Captured gateway payment ID is missing")

    expected_provider_order_id = (hint.payment_provider_order_id or "").strip()
    conflict_provider_order_id = (hint.conflict_provider_order_id or "").strip()
    if not expected_provider_order_id:
        raise GatewayPaymentMismatchError("Original provider order ID is missing")
    if conflict_provider_order_id and conflict_provider_order_id != expected_provider_order_id:
        raise GatewayPaymentMismatchError("Conflict provider order ID mismatch")

    expected_amount = Decimal(str(hint.payment_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    conflict_amount = Decimal(str(hint.captured_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    order_total_amount = Decimal(str(hint.order_total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if (
        conflict_amount <= Decimal("0.00")
        or conflict_amount != expected_amount
        or order_total_amount != expected_amount
    ):
        raise GatewayPaymentMismatchError("Conflict captured amount does not match expected payment amount")

    expected_currency = (hint.payment_currency or "").strip().upper()
    if (
        not expected_currency
        or (hint.conflict_currency or "").strip().upper() != expected_currency
        or (hint.order_currency or "").strip().upper() != expected_currency
    ):
        raise GatewayPaymentMismatchError("Conflict currency mismatch")

    # ------------------------------------------------------------------
    # Phase 2: Fetch & verify live gateway capture OUTSIDE DB locks
    # ------------------------------------------------------------------
    gateway_payment = fetch_razorpay_payment(gateway_payment_id)
    sanitized_gw = _validate_gateway_capture_for_recovery(
        gateway_payment,
        expected_gateway_payment_id=gateway_payment_id,
        expected_provider_order_id=expected_provider_order_id,
        expected_amount=expected_amount,
        expected_currency=expected_currency,
    )

    # ------------------------------------------------------------------
    # Phase 3: Reacquire canonical locks, revalidate, and recover atomically
    # ------------------------------------------------------------------
    try:
        (
            order,
            seller_orders,
            order_payments,
            payment,
            _,
            conflict,
        ) = _load_locked_recovery_hierarchy(
            db,
            order_id=hint_order_id,
            payment_id=hint_payment_id,
            conflict_id=conflict_id,
        )

        # Idempotent replay if a concurrent worker recovered this conflict during Phase 2
        if conflict.status == "recovered":
            result = _build_idempotent_recovered_result(
                conflict=conflict, payment=payment, order=order
            )
            db.commit()
            return result

        if conflict.status != "open":
            raise CaptureConflictAlreadyResolvedError(
                f"Capture conflict is already resolved with status '{conflict.status}'"
            )

        # Revalidate gateway response against live locked Payment/Order/Conflict state
        live_currency = (payment.currency or "").strip().upper()
        live_amount = Decimal(str(payment.amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        live_order_total = Decimal(str(order.total_amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        live_provider_order_id = (payment.provider_order_id or "").strip()
        if (
            (conflict.gateway_payment_id or "").strip() != gateway_payment_id
            or (conflict.provider or "").strip().lower() != "razorpay"
            or (payment.provider or "").strip().lower() != "razorpay"
            or not live_provider_order_id
            or (
                conflict.provider_order_id
                and conflict.provider_order_id.strip() != live_provider_order_id
            )
        ):
            raise GatewayPaymentMismatchError("Conflict provider identifiers do not match payment")

        if (
            Decimal(str(conflict.captured_amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            != live_amount
            or live_order_total != live_amount
            or live_amount <= Decimal("0.00")
            or (conflict.currency or "").strip().upper() != live_currency
            or (order.currency or "").strip().upper() != live_currency
        ):
            raise GatewayPaymentMismatchError("Payment amount or currency mismatch under lock")

        _validate_gateway_capture_for_recovery(
            gateway_payment,
            expected_gateway_payment_id=gateway_payment_id,
            expected_provider_order_id=live_provider_order_id,
            expected_amount=live_amount,
            expected_currency=live_currency,
        )

        # Validate Order & SellerOrders eligibility
        if order.business_id is not None or not seller_orders:
            raise InvalidRecoveryOrderStateError(
                "Only marketplace orders are eligible for capture conflict recovery"
            )
        if order.payment_status != "unpaid":
            raise InvalidRecoveryOrderStateError(
                f"Order is already in payment status '{order.payment_status}'"
            )
        if order.status != "pending":
            raise InvalidRecoveryOrderStateError(
                f"Order has progressed to status '{order.status}' and cannot be recovered"
            )
        if order.refund_status != "none":
            raise InvalidRecoveryOrderStateError(
                f"Order refund status '{order.refund_status}' blocks recovery"
            )
        for so in seller_orders:
            if so.status != "pending":
                raise InvalidRecoveryOrderStateError(
                    f"SellerOrder {so.seller_order_number} has progressed to '{so.status}'"
                )
            if so.refund_status != "none":
                raise InvalidRecoveryOrderStateError(
                    f"SellerOrder {so.seller_order_number} has refund status '{so.refund_status}'"
                )
            if (so.currency or "").strip().upper() != live_currency:
                raise GatewayPaymentMismatchError(
                    f"SellerOrder {so.seller_order_number} currency mismatch"
                )

        # Validate competing Payment attempts on this Order
        for other_pay in order_payments:
            if other_pay.id == payment.id:
                continue
            if other_pay.status in {"captured", "partially_refunded", "refunded"}:
                raise CompetingPaymentError(
                    "Another payment on this order has already been captured or refunded"
                )
            if other_pay.status in {"pending", "initiated", "authorized"}:
                raise CompetingPaymentError(
                    f"An active competing payment attempt ({other_pay.status}) exists on this order"
                )

        if payment.status in {"captured", "partially_refunded", "refunded"}:
            raise InvalidRecoveryOrderStateError(
                f"Original payment is already '{payment.status}'"
            )
        if payment.status != "failed":
            raise RecoveryEligibilityError(
                f"Original payment must be 'failed' for recovery, got '{payment.status}'"
            )

        # Reject if the captured gateway payment ID is already assigned to another local Payment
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

        # Lock Order Refund rows strictly after PaymentCaptureConflict (id ASC)
        # and before Inventory (variant_id ASC), then reject unsafe refunds.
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
        unsafe_refund = next(
            (
                ref
                for ref in order_refunds
                if ref.status in {"pending", "processing", "processed"}
                and (
                    not ref.is_orphaned_capture_refund
                    or ref.id == conflict.recovery_refund_id
                    or (ref.provider_payment_id or "").strip() == gateway_payment_id
                )
            ),
            None,
        )
        if unsafe_refund is not None:
            raise InvalidRecoveryOrderStateError(
                "An existing refund makes recovering this capture conflict unsafe"
            )

        existing_capture_entry = db.execute(
            select(SellerLedgerEntry.id)
            .where(
                SellerLedgerEntry.seller_order_id.in_([so.id for so in seller_orders]),
                SellerLedgerEntry.entry_type.in_(
                    (
                        "gross_earning",
                        "shipping_earning",
                        "marketplace_commission",
                        "gateway_fee",
                    )
                ),
            )
            .limit(1)
        ).scalar_one_or_none()
        if existing_capture_entry is not None:
            raise InvalidRecoveryOrderStateError(
                "Existing seller capture ledger entries block conflict recovery"
            )

        # Lock Inventory (variant_id ASC) -> InventoryReservation (id ASC) & re-reserve
        reactivated_count = revalidate_and_reactivate_reservations_for_recovery(
            db,
            marketplace_order_id=order.id,
            now=now,
            reservation_error_cls=ReservationRecoveryError,
            insufficient_inventory_error_cls=InsufficientRecoveryInventoryError,
        )

        # Atomically finalize capture, order payment status, fees, commissions & ledger entries
        finalize_captured_payment(
            db,
            order=order,
            payment=payment,
            seller_orders=seller_orders,
            gateway_payment_id=gateway_payment_id,
            gateway_payment=gateway_payment,
            gateway_response_payload=sanitized_gw,
            detected_via="recovery",
            allow_failed_recovery=True,
        )
        recalculate_marketplace_order_status(db, order, seller_orders)

        recovery_ts = now or datetime.now(timezone.utc)
        clean_notes = (resolution_notes or "").strip() or (
            f"Recovered orphaned capture via gateway payment {gateway_payment_id}"
        )
        conflict.status = "recovered"
        conflict.resolved_by_user_id = admin.id
        conflict.resolved_at = recovery_ts
        conflict.resolution_notes = clean_notes
        conflict.gateway_response = sanitized_gw

        create_reconciliation_log(
            db=db,
            entity_type="payment",
            entity_id=payment.id,
            provider=payment.provider,
            previous_status="failed",
            gateway_status="captured",
            resulting_status=payment.status,
            result="reconciled",
            error=None,
        )

        db.flush()
        ledger_posted = db.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.payment_id == payment.id
            )
        ).scalar_one()

        result = _build_recovery_result(
            result="recovered",
            conflict=conflict,
            payment=payment,
            order=order,
            reactivated_reservations=reactivated_count,
            ledger_entries_posted=int(ledger_posted),
            already_recovered=False,
        )
        if on_before_commit is not None:
            on_before_commit(db, result)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise

from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
import threading
from typing import Any
from uuid import UUID, uuid4

import razorpay.errors
import requests
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.error_handling import ExternalServiceError
from app.core.metrics import admin_conflict_audit_failures_total

from app.models.admin_audit_outbox import AdminAuditOutbox

from app.models.inventory import Inventory
from app.models.inventory_reservation import InventoryReservation
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.payment_capture_conflict import PaymentCaptureConflict
from app.models.reconciliation_log import ReconciliationLog
from app.models.refund import Refund
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.user import User
from app.schemas.payment_capture_conflict import (
    AdminConflictRefundResponse,
    ConflictOrderSummary,
    ConflictPaymentSummary,
    ConflictReconciliationLogItem,
    ConflictResolutionInfo,
    ConflictSellerOrderSummary,
    PaymentCaptureConflictDetailResponse,
    PaymentCaptureConflictSummaryResponse,
    SanitizedGatewayMetadata,
)
from app.schemas.refund import RefundResponse
from app.services.pagination import apply_sorting, build_paginated_response
from app.services.payment_service import (
    CaptureConflictAlreadyResolvedError,
    CaptureConflictNotFoundError,
    MONEY_QUANT,
    RecoveryEligibilityError,
    _SAFE_GATEWAY_CAPTURE_KEYS,
    recover_payment_capture_conflict,
)
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.refund_service import (
    initiate_orphaned_capture_refund,
    sync_orphaned_capture_refund,
)

logger = logging.getLogger(__name__)

CONFLICT_SORT_COLUMNS = {
    "created_at": PaymentCaptureConflict.created_at,
    "resolved_at": PaymentCaptureConflict.resolved_at,
    "status": PaymentCaptureConflict.status,
    "captured_amount": PaymentCaptureConflict.captured_amount,
}

_SAFE_ACQUIRER_SUBKEY_BLOCKLIST = {
    "secret",
    "key",
    "token",
    "signature",
    "authorization",
    "password",
    "credential",
}


def sanitize_gateway_metadata(raw_payload: dict | None) -> SanitizedGatewayMetadata | None:
    """Project only explicitly allowlisted, non-sensitive gateway capture fields."""
    if not isinstance(raw_payload, dict):
        return None
    filtered: dict = {}
    for key in _SAFE_GATEWAY_CAPTURE_KEYS:
        if key not in raw_payload:
            continue
        val = raw_payload[key]
        if key == "acquirer_data" and isinstance(val, dict):
            safe_acq = {
                str(k): v
                for k, v in val.items()
                if not any(b in str(k).lower() for b in _SAFE_ACQUIRER_SUBKEY_BLOCKLIST)
            }
            filtered[key] = safe_acq
        else:
            filtered[key] = val
    if not filtered:
        return None
    return SanitizedGatewayMetadata(**filtered)


def _sanitize_audit_summary(raw_text: str | None) -> str | None:
    """Strip stack frames, SQL internals, and credential-like tokens before returning/storing log summaries."""
    if not raw_text:
        return None
    text_val = str(raw_text).strip()
    lowered = text_val.lower()
    if (
        "traceback (most recent" in lowered
        or "sqlalchemy." in lowered
        or 'file "' in lowered
    ):
        return "Internal processing event logged"
    first_line = text_val.splitlines()[0]
    scrubbed = re.sub(
        r"(?i)(rzp_[A-Za-z0-9_]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9._-]+|bearer\s+\S+|(?:secret|signature|password|token|api_key|key_secret|authorization|\bkey)\s*[:=]\s*\S+)",
        "[REDACTED]",
        first_line,
    )
    return scrubbed[:500]


def _normalize_filter_datetime(value: datetime | date, *, end_of_day: bool) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return datetime.combine(
        value,
        time.max if end_of_day else time.min,
        tzinfo=timezone.utc,
    )


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _build_conflict_summary_item(
    conflict: PaymentCaptureConflict,
    *,
    payment_number: str,
    payment_status: str,
    order_number: str,
    order_status: str,
    order_payment_status: str,
) -> PaymentCaptureConflictSummaryResponse:
    return PaymentCaptureConflictSummaryResponse(
        id=conflict.id,
        payment_id=conflict.payment_id,
        payment_number=payment_number,
        payment_status=payment_status,
        order_id=conflict.order_id,
        order_number=order_number,
        order_status=order_status,
        order_payment_status=order_payment_status,
        provider=conflict.provider,
        provider_order_id=conflict.provider_order_id,
        gateway_payment_id=conflict.gateway_payment_id,
        captured_amount=conflict.captured_amount,
        currency=conflict.currency,
        detected_via=conflict.detected_via,  # type: ignore[arg-type]
        status=conflict.status,  # type: ignore[arg-type]
        resolved_by_user_id=conflict.resolved_by_user_id,
        recovery_refund_id=conflict.recovery_refund_id,
        resolution_notes=_sanitize_audit_summary(conflict.resolution_notes),
        resolved_at=conflict.resolved_at,
        created_at=conflict.created_at,
        updated_at=conflict.updated_at,
        gateway_metadata=sanitize_gateway_metadata(conflict.gateway_response),
    )


def list_payment_capture_conflicts_for_admin(
    db: Session,
    *,
    status: str | None = None,
    payment_id: UUID | None = None,
    order_id: UUID | None = None,
    gateway_payment_id: str | None = None,
    detected_via: str | None = None,
    created_from: datetime | date | None = None,
    created_to: datetime | date | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
) -> dict:
    """
    Paginated marketplace-admin conflict list using a single joined SELECT
    to eliminate N+1 queries while applying deterministic ID tie-breaking.
    """
    norm_from = (
        _normalize_filter_datetime(created_from, end_of_day=False)
        if created_from is not None
        else None
    )
    norm_to = (
        _normalize_filter_datetime(created_to, end_of_day=True)
        if created_to is not None
        else None
    )
    if norm_from is not None and norm_to is not None and norm_from > norm_to:
        raise ValueError("created_from cannot be after created_to")

    stmt = (
        select(
            PaymentCaptureConflict,
            Payment.payment_number,
            Payment.status.label("payment_status"),
            Order.order_number,
            Order.status.label("order_status"),
            Order.payment_status.label("order_payment_status"),
        )
        .join(Payment, Payment.id == PaymentCaptureConflict.payment_id)
        .join(Order, Order.id == PaymentCaptureConflict.order_id)
    )

    if status is not None:
        stmt = stmt.where(PaymentCaptureConflict.status == status)
    if payment_id is not None:
        stmt = stmt.where(PaymentCaptureConflict.payment_id == payment_id)
    if order_id is not None:
        stmt = stmt.where(PaymentCaptureConflict.order_id == order_id)
    if gateway_payment_id is not None:
        cleaned_gpid = gateway_payment_id.strip()
        if cleaned_gpid:
            stmt = stmt.where(
                PaymentCaptureConflict.gateway_payment_id == cleaned_gpid
            )
    if detected_via is not None:
        stmt = stmt.where(PaymentCaptureConflict.detected_via == detected_via)
    if norm_from is not None:
        stmt = stmt.where(PaymentCaptureConflict.created_at >= norm_from)
    if norm_to is not None:
        stmt = stmt.where(PaymentCaptureConflict.created_at <= norm_to)

    total = db.execute(
        select(func.count()).select_from(stmt.order_by(None).subquery())
    ).scalar_one()

    sorted_stmt = apply_sorting(
        stmt, PaymentCaptureConflict, CONFLICT_SORT_COLUMNS, sort_by, sort_order
    )

    skip = (page - 1) * page_size
    if total == 0 or skip >= total:
        return build_paginated_response([], total, page, page_size)

    rows = db.execute(sorted_stmt.offset(skip).limit(page_size)).all()
    items = [
        _build_conflict_summary_item(
            row[0],
            payment_number=row[1],
            payment_status=row[2],
            order_number=row[3],
            order_status=row[4],
            order_payment_status=row[5],
        )
        for row in rows
    ]
    return build_paginated_response(items, total, page, page_size)


def _find_associated_orphaned_refund(
    conflict: PaymentCaptureConflict,
    orphaned_refunds: list[Refund],
) -> Refund | None:
    """Resolve ONLY an orphaned capture Refund attributed strictly to this conflict."""
    if conflict.recovery_refund_id is not None:
        linked = next(
            (r for r in orphaned_refunds if r.id == conflict.recovery_refund_id),
            None,
        )
        if linked is not None:
            return linked

    gpid = (conflict.gateway_payment_id or "").strip()
    matching = [
        r
        for r in orphaned_refunds
        if r.payment_id == conflict.payment_id
        and r.order_id == conflict.order_id
        and r.is_orphaned_capture_refund
        and (r.provider_payment_id or "").strip() == gpid
    ]
    if not matching:
        return None
    matching.sort(key=lambda r: (r.created_at, str(r.id)), reverse=True)
    return matching[0]


def _assess_informational_eligibility(
    db: Session,
    *,
    conflict: PaymentCaptureConflict,
    payment: Payment,
    order: Order,
    seller_orders: list[SellerOrder],
    order_refunds: list[Refund],
) -> tuple[bool, list[str], bool, list[str]]:
    """
    Compute read-only informational Option A & Option B eligibility indicators
    without making external gateway calls or mutating state.
    """
    rec_reasons: list[str] = []
    ref_reasons: list[str] = []

    if conflict.status != "open":
        rec_reasons.append(f"Conflict status is '{conflict.status}', expected 'open'")
        ref_reasons.append(f"Conflict status is '{conflict.status}', expected 'open'")

    if conflict.recovery_refund_id is not None:
        ref_reasons.append("Conflict is already linked to a recovery refund")

    gpid = (conflict.gateway_payment_id or "").strip()
    if not gpid:
        rec_reasons.append("Captured gateway payment ID is missing")
        ref_reasons.append("Captured gateway payment ID is missing")

    if (conflict.provider or "").strip().lower() != "razorpay" or (
        payment.provider or ""
    ).strip().lower() != "razorpay":
        rec_reasons.append("Unsupported payment provider")
        ref_reasons.append("Unsupported payment provider")

    poid = (payment.provider_order_id or "").strip()
    cpoid = (conflict.provider_order_id or "").strip()
    if not poid:
        rec_reasons.append("Original provider order ID is missing")
        ref_reasons.append("Original provider order ID is missing")
    elif cpoid and cpoid != poid:
        rec_reasons.append("Conflict provider order ID mismatch")
        ref_reasons.append("Conflict provider order ID mismatch")

    conf_cur = (conflict.currency or "").strip().upper()
    pay_cur = (payment.currency or "").strip().upper()
    ord_cur = (order.currency or "").strip().upper()
    if not conf_cur or conf_cur != pay_cur or conf_cur != ord_cur:
        rec_reasons.append("Currency mismatch across conflict, payment, and order")
        ref_reasons.append("Currency mismatch across conflict, payment, and order")

    conf_amt = Decimal(str(conflict.captured_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    pay_amt = Decimal(str(payment.amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    ord_amt = Decimal(str(order.total_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if conf_amt <= Decimal("0.00"):
        rec_reasons.append("Captured amount must be positive")
        ref_reasons.append("Captured amount must be positive")
    elif conf_amt != pay_amt or ord_amt != pay_amt:
        rec_reasons.append("Captured amount does not match payment/order total")

    if order.business_id is not None or not seller_orders:
        rec_reasons.append("Order is not a valid marketplace order")
        if order.business_id is not None:
            ref_reasons.append("Order is not a marketplace order")

    if order.payment_status != "unpaid":
        rec_reasons.append(f"Order payment_status is '{order.payment_status}'")
        ref_reasons.append(f"Order payment_status is '{order.payment_status}'")

    if order.status != "pending":
        rec_reasons.append(f"Order status is '{order.status}', expected 'pending'")
    if order.refund_status != "none":
        rec_reasons.append(f"Order refund_status is '{order.refund_status}'")

    for so in seller_orders:
        if so.status != "pending":
            rec_reasons.append(
                f"SellerOrder {so.seller_order_number} is '{so.status}'"
            )
            break
    for so in seller_orders:
        if so.refund_status != "none":
            rec_reasons.append(
                f"SellerOrder {so.seller_order_number} refund_status is '{so.refund_status}'"
            )
            break
    for so in seller_orders:
        if conf_cur and (so.currency or "").strip().upper() != conf_cur:
            rec_reasons.append(
                f"SellerOrder {so.seller_order_number} currency mismatch"
            )
            break

    if payment.status != "failed":
        msg = f"Local payment status is '{payment.status}', expected 'failed'"
        rec_reasons.append(msg)
        ref_reasons.append(msg)

    other_payments = (
        db.execute(
            select(Payment.id, Payment.status).where(
                Payment.order_id == order.id,
                Payment.id != payment.id,
            )
        )
        .all()
    )
    if any(p_status in {"captured", "partially_refunded", "refunded"} for _, p_status in other_payments):
        msg = "Another payment on this order is already captured or refunded"
        rec_reasons.append(msg)
        ref_reasons.append(msg)
    elif any(p_status in {"pending", "initiated", "authorized"} for _, p_status in other_payments):
        rec_reasons.append("An active competing payment attempt exists on this order")

    if gpid:
        other_owner = db.execute(
            select(Payment.id)
            .where(
                Payment.provider == payment.provider,
                Payment.provider_payment_id == gpid,
                Payment.id != payment.id,
            )
            .limit(1)
        ).scalar_one_or_none()
        if other_owner is not None:
            msg = "Captured gateway payment ID belongs to another local payment"
            rec_reasons.append(msg)
            ref_reasons.append(msg)

    for ref in order_refunds:
        if ref.status not in {"pending", "processing", "processed"}:
            continue
        if not ref.is_orphaned_capture_refund:
            rec_reasons.append("An existing non-orphaned refund blocks recovery")
            ref_reasons.append("An existing non-orphaned refund blocks orphaned refund")
            break
        if ref.id == conflict.recovery_refund_id or (ref.provider_payment_id or "").strip() == gpid:
            rec_reasons.append("An active or processed orphaned refund exists for this conflict")
            ref_reasons.append("An orphaned capture refund has already been initiated")
            break

    if seller_orders:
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
            rec_reasons.append("Existing seller capture ledger entries block recovery")

    # Bulk check items, reservations, and inventories without N+1 queries
    if order.business_id is None and seller_orders:
        order_items = (
            db.execute(
                select(OrderItem)
                .where(OrderItem.order_id == order.id)
                .order_by(OrderItem.variant_id.asc(), OrderItem.id.asc())
            )
            .scalars()
            .all()
        )
        reservations = (
            db.execute(
                select(InventoryReservation)
                .where(InventoryReservation.marketplace_order_id == order.id)
            )
            .scalars()
            .all()
        )
        if not order_items or len(reservations) != len(order_items):
            rec_reasons.append("Order inventory reservations are incomplete")
        else:
            res_by_item = {r.order_item_id: r for r in reservations}
            variant_ids = sorted(
                {oi.variant_id for oi in order_items if oi.variant_id is not None}
            )
            invs = (
                db.execute(
                    select(Inventory).where(Inventory.variant_id.in_(variant_ids))
                )
                .scalars()
                .all()
                if variant_ids
                else []
            )
            inv_by_variant = {inv.variant_id: inv for inv in invs}
            needed_released_by_variant: dict[UUID, int] = {}
            now_utc = datetime.now(timezone.utc)
            for oi in order_items:
                res = res_by_item.get(oi.id)
                if oi.variant_id is None or res is None:
                    rec_reasons.append("Missing variant or reservation record")
                    break
                if res.consumed_quantity > 0 or res.status in {"consumed", "partially_consumed"}:
                    rec_reasons.append("Order reservations have already been consumed")
                    break
                if res.status == "expired" or (
                    res.status == "reserved" and _normalize_utc(res.expires_at) <= now_utc
                ):
                    rec_reasons.append("Order reservations have expired")
                    break
                if res.status not in {"released", "reserved"}:
                    rec_reasons.append(f"Unexpected reservation status '{res.status}'")
                    break
                if res.status == "released":
                    needed_released_by_variant[oi.variant_id] = (
                        needed_released_by_variant.get(oi.variant_id, 0) + oi.quantity
                    )
            for vid, qty_needed in needed_released_by_variant.items():
                inv = inv_by_variant.get(vid)
                if inv is None or (inv.quantity_on_hand - inv.reserved_quantity) < qty_needed:
                    rec_reasons.append("Insufficient available inventory to re-reserve order")
                    break

    return (
        len(rec_reasons) == 0,
        rec_reasons,
        len(ref_reasons) == 0,
        ref_reasons,
    )


def get_payment_capture_conflict_detail_for_admin(
    db: Session,
    *,
    conflict_id: UUID,
) -> PaymentCaptureConflictDetailResponse:
    """Fetch complete, sanitized capture conflict detail using constant-count bulk queries."""
    row = db.execute(
        select(PaymentCaptureConflict, Payment, Order)
        .join(Payment, Payment.id == PaymentCaptureConflict.payment_id)
        .join(Order, Order.id == PaymentCaptureConflict.order_id)
        .where(PaymentCaptureConflict.id == conflict_id)
    ).one_or_none()
    if row is None:
        raise ValueError("Payment capture conflict not found")

    conflict, payment, order = row

    seller_orders = (
        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
        )
        .scalars()
        .all()
    )

    order_refunds = (
        db.execute(
            select(Refund)
            .where(Refund.order_id == order.id)
            .order_by(Refund.created_at.desc(), Refund.id.desc())
        )
        .scalars()
        .all()
    )
    orphaned_refund = _find_associated_orphaned_refund(
        conflict,
        [r for r in order_refunds if r.is_orphaned_capture_refund],
    )
    related_refund_ids = [
        r.id
        for r in order_refunds
        if r.is_orphaned_capture_refund
        and (
            r.id == conflict.recovery_refund_id
            or (
                r.payment_id == conflict.payment_id
                and (r.provider_payment_id or "").strip()
                == (conflict.gateway_payment_id or "").strip()
            )
        )
    ]

    log_clauses = [
        (
            (ReconciliationLog.entity_type == "payment_capture_conflict")
            & (ReconciliationLog.entity_id == conflict.id)
        ),
        (
            (ReconciliationLog.entity_type == "payment")
            & (ReconciliationLog.entity_id == payment.id)
        ),
    ]
    if related_refund_ids:
        log_clauses.append(
            (ReconciliationLog.entity_type == "refund")
            & (ReconciliationLog.entity_id.in_(related_refund_ids))
        )

    logs = (
        db.execute(
            select(ReconciliationLog)
            .where(or_(*log_clauses))
            .order_by(ReconciliationLog.created_at.desc(), ReconciliationLog.id.desc())
        )
        .scalars()
        .all()
    )

    (
        recovery_eligible,
        rec_reasons,
        refund_eligible,
        ref_reasons,
    ) = _assess_informational_eligibility(
        db,
        conflict=conflict,
        payment=payment,
        order=order,
        seller_orders=seller_orders,
        order_refunds=order_refunds,
    )

    return PaymentCaptureConflictDetailResponse(
        id=conflict.id,
        status=conflict.status,  # type: ignore[arg-type]
        provider=conflict.provider,
        provider_order_id=conflict.provider_order_id,
        gateway_payment_id=conflict.gateway_payment_id,
        captured_amount=conflict.captured_amount,
        currency=conflict.currency,
        detected_via=conflict.detected_via,  # type: ignore[arg-type]
        created_at=conflict.created_at,
        updated_at=conflict.updated_at,
        resolved_at=conflict.resolved_at,
        resolved_by_user_id=conflict.resolved_by_user_id,
        resolution_notes=_sanitize_audit_summary(conflict.resolution_notes),
        recovery_refund_id=conflict.recovery_refund_id,
        gateway_metadata=sanitize_gateway_metadata(conflict.gateway_response),
        payment=ConflictPaymentSummary(
            id=payment.id,
            payment_number=payment.payment_number,
            status=payment.status,
            provider=payment.provider,
            provider_order_id=payment.provider_order_id,
            original_provider_payment_id=payment.provider_payment_id,
            amount=payment.amount,
            currency=payment.currency,
            created_at=payment.created_at,
            updated_at=payment.updated_at,
        ),
        order=ConflictOrderSummary(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_status=order.payment_status,
            refund_status=order.refund_status,
            total_amount=order.total_amount,
            currency=order.currency,
            created_at=order.created_at,
        ),
        seller_orders=[
            ConflictSellerOrderSummary(
                id=so.id,
                seller_order_number=so.seller_order_number,
                business_id=so.business_id,
                store_id=so.store_id,
                subtotal=so.subtotal,
                shipping_fee=so.shipping_fee,
                discount_amount=so.discount_amount,
                total_amount=so.total_amount,
                currency=so.currency,
                status=so.status,
                refund_status=so.refund_status,
            )
            for so in seller_orders
        ],
        resolution=ConflictResolutionInfo(
            recovery_eligible=recovery_eligible,
            recovery_ineligibility_reasons=rec_reasons,
            refund_eligible=refund_eligible,
            refund_ineligibility_reasons=ref_reasons,
            eligibility_is_informational=True,
            recovery_refund=(
                RefundResponse.model_validate(orphaned_refund)
                if orphaned_refund is not None
                else None
            ),
            reconciliation_history=[
                ConflictReconciliationLogItem(
                    id=log.id,
                    entity_type=log.entity_type,
                    entity_id=log.entity_id,
                    provider=log.provider,
                    local_status_before=log.local_status_before,
                    gateway_status=log.gateway_status,
                    local_status_after=log.local_status_after,
                    outcome=log.outcome,
                    summary=_sanitize_audit_summary(log.error_message),
                    created_at=log.created_at,
                )
                for log in logs
            ],
        ),
    )


def get_orphaned_refund_for_conflict(
    db: Session,
    *,
    conflict_id: UUID,
) -> tuple[PaymentCaptureConflict, Refund]:
    """
    Resolve ONLY the orphaned capture Refund strictly attributed to conflict_id.
    Raises ValueError('... not found') when either conflict or its exact refund does not exist,
    preserving strict cross-conflict isolation.
    """
    conflict = db.execute(
        select(PaymentCaptureConflict).where(PaymentCaptureConflict.id == conflict_id)
    ).scalar_one_or_none()
    if conflict is None:
        raise ValueError("Payment capture conflict not found")

    orphaned_refunds = (
        db.execute(
            select(Refund)
            .where(
                Refund.payment_id == conflict.payment_id,
                Refund.order_id == conflict.order_id,
                Refund.is_orphaned_capture_refund.is_(True),
            )
            .order_by(Refund.created_at.desc(), Refund.id.desc())
        )
        .scalars()
        .all()
    )
    refund = _find_associated_orphaned_refund(conflict, orphaned_refunds)
    if refund is None:
        raise ValueError("Associated orphaned capture refund not found")

    if (refund.provider_payment_id or "").strip() != (
        conflict.gateway_payment_id or ""
    ).strip():
        raise ValueError("Associated orphaned capture refund not found")

    return conflict, refund


def to_admin_conflict_refund_response(
    conflict: PaymentCaptureConflict,
    refund: Refund,
) -> AdminConflictRefundResponse:
    return AdminConflictRefundResponse(
        refund_id=refund.id,
        conflict_id=conflict.id,
        payment_id=refund.payment_id,
        order_id=refund.order_id,
        refund_number=refund.refund_number,
        provider=refund.provider,
        provider_payment_id=refund.provider_payment_id,
        provider_refund_id=refund.provider_refund_id,
        amount=refund.amount,
        currency=refund.currency,
        refund_status=refund.status,
        conflict_status=conflict.status,  # type: ignore[arg-type]
        resolution_state=conflict.status,  # type: ignore[arg-type]
        resolution_notes=_sanitize_audit_summary(conflict.resolution_notes),
        resolved_by_user_id=conflict.resolved_by_user_id,
        resolved_at=conflict.resolved_at,
        created_at=refund.created_at,
        updated_at=refund.updated_at,
    )


_SAFE_GATEWAY_OR_DOMAIN_ERRORS = (
    CaptureConflictAlreadyResolvedError,
    RecoveryEligibilityError,
    ValueError,
    ExternalServiceError,
    razorpay.errors.BadRequestError,
    razorpay.errors.GatewayError,
    razorpay.errors.ServerError,
    TimeoutError,
    ConnectionError,
    OSError,
    requests.exceptions.RequestException,
)


def record_admin_conflict_action_audit(
    db: Session,
    *,
    admin_user_id: UUID | None,
    conflict_id: UUID,
    provider: str,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    resolution_notes: str | None,
    result: str,
    refund_id: UUID | None = None,
    error_classification: str | None = None,
    idempotency_key: str | None = None,
    occurred_at: datetime | None = None,
    commit: bool = True,
) -> bool:
    """
    Record administrative conflict action metadata in ReconciliationLog + structured logs
    without creating duplicate financial entries or overwriting original conflict detection metadata.

    When idempotency_key is provided, locks the parent PaymentCaptureConflict row and skips
    insertion if an entry with that audit_key already exists (safe retry & no duplicates).
    Returns True if a new ReconciliationLog row was inserted, False on idempotent replay.
    """
    ts = occurred_at or datetime.now(timezone.utc)
    clean_notes = (_sanitize_audit_summary(resolution_notes) or "")[:180]
    parts = [
        f"admin_user_id={admin_user_id}",
        f"action={action_type}",
        f"result={result}",
        f"timestamp={ts.isoformat()}",
    ]
    if refund_id is not None:
        parts.append(f"refund_id={refund_id}")
    if error_classification:
        clean_err = re.sub(r"[^A-Za-z0-9_.-]", "", error_classification)[:60]
        if clean_err:
            parts.append(f"error_class={clean_err}")
    if clean_notes:
        parts.append(f"notes={clean_notes}")
    if idempotency_key:
        # Insert delimited audit_key right after timestamp so bounded truncation never clips it
        parts.insert(4, f"audit_key=[{idempotency_key}]")

    audit_note = _sanitize_audit_summary("; ".join(parts))

    logger.info(
        "Admin capture conflict action %s on conflict %s -> %s",
        action_type,
        conflict_id,
        result,
        extra={
            "admin_user_id": str(admin_user_id) if admin_user_id is not None else None,
            "conflict_id": str(conflict_id),
            "refund_id": str(refund_id) if refund_id is not None else None,
            "action_type": action_type,
            "result": result,
            "error_classification": error_classification,
            "audit_key": idempotency_key,
            "timestamp": ts.isoformat(),
        },
    )

    if idempotency_key:
        db.execute(
            select(PaymentCaptureConflict.id)
            .where(PaymentCaptureConflict.id == conflict_id)
            .with_for_update()
        ).scalar_one_or_none()
        existing = db.execute(
            select(ReconciliationLog.id)
            .where(
                ReconciliationLog.entity_type == "payment_capture_conflict",
                ReconciliationLog.entity_id == conflict_id,
                ReconciliationLog.error_message.contains(f"audit_key=[{idempotency_key}]"),
            )
            .limit(1)
        ).scalar_one_or_none()
        if existing is not None:
            if commit:
                db.rollback()
            return False

    create_reconciliation_log(
        db=db,
        entity_type="payment_capture_conflict",
        entity_id=conflict_id,
        provider=provider,
        previous_status=previous_status,
        gateway_status=action_type[:30],
        resulting_status=resulting_status,
        result=result[:50],
        error=audit_note,
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return True


def _record_audit_safely(
    db: Session,
    *,
    admin_user_id: UUID | None,
    conflict_id: UUID,
    provider: str,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    resolution_notes: str | None,
    result: str,
    refund_id: UUID | None = None,
    error_classification: str | None = None,
    idempotency_key: str | None = None,
    occurred_at: datetime | None = None,
    outbox_id: UUID | None = None,
    _delivery_status: list[str] | None = None,
) -> dict:
    """
    Persist an admin conflict audit record safely without rolling back or misrepresenting
    any already-committed financial operation if audit persistence fails.

    Returns sanitized reconstruction payload for operational logging / idempotent retry.
    """
    ts = occurred_at or datetime.now(timezone.utc)
    reconstruction_payload = {
        "admin_user_id": admin_user_id,
        "conflict_id": conflict_id,
        "provider": provider,
        "action_type": action_type,
        "previous_status": previous_status,
        "resulting_status": resulting_status,
        "resolution_notes": _sanitize_audit_summary(resolution_notes),
        "result": result,
        "refund_id": refund_id,
        "error_classification": error_classification,
        "idempotency_key": idempotency_key,
        "occurred_at": ts,
    }
    try:
        if outbox_id is not None:
            inserted = deliver_admin_audit_outbox_event(db, outbox_id=outbox_id)
        else:
            inserted = record_admin_conflict_action_audit(
                db,
                admin_user_id=admin_user_id,
                conflict_id=conflict_id,
                provider=provider,
                action_type=action_type,
                previous_status=previous_status,
                resulting_status=resulting_status,
                resolution_notes=resolution_notes,
                result=result,
                refund_id=refund_id,
                error_classification=error_classification,
                idempotency_key=idempotency_key,
                occurred_at=ts,
            )
        if _delivery_status is not None:
            _delivery_status.append("delivered" if inserted else "already_delivered")
    except Exception as exc:
        db.rollback()
        if outbox_id is not None:
            _record_outbox_delivery_failure(db, outbox_id=outbox_id, error=exc)
        if _delivery_status is not None:
            _delivery_status.append("failed")
        admin_conflict_audit_failures_total.inc(action=action_type)
        logger.error(
            "Admin conflict audit persistence failed; durable context preserved for reconstruction",
            extra={
                "error_type": type(exc).__name__,
                "audit_reconstruction": {
                    k: (
                        v.isoformat()
                        if isinstance(v, datetime)
                        else (str(v) if isinstance(v, UUID) else v)
                    )
                    for k, v in reconstruction_payload.items()
                },
            },
        )
    return reconstruction_payload


def enqueue_admin_audit_outbox_in_tx(
    db: Session,
    *,
    idempotency_key: str,
    admin_user_id: UUID | None,
    conflict_id: UUID,
    provider: str,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    outcome: str,
    resolution_notes: str | None,
    refund_id: UUID | None = None,
    error_classification: str | None = None,
    occurred_at: datetime | None = None,
) -> AdminAuditOutbox:
    """
    Idempotently insert an AdminAuditOutbox row inside the caller's open transaction
    (without committing) so the audit event commits atomically with financial/conflict changes.
    """
    ts = occurred_at or datetime.now(timezone.utc)
    clean_notes = _sanitize_audit_summary(resolution_notes)
    values = {
        "id": uuid4(),
        "idempotency_key": idempotency_key[:180],
        "admin_user_id": admin_user_id,
        "conflict_id": conflict_id,
        "refund_id": refund_id,
        "provider": (provider or "razorpay")[:50],
        "action_type": action_type[:30],
        "previous_status": previous_status[:30] if previous_status else None,
        "resulting_status": resulting_status[:30] if resulting_status else None,
        "outcome": outcome[:50],
        "error_classification": (
            error_classification[:100] if error_classification else None
        ),
        "resolution_notes": clean_notes,
        "occurred_at": ts,
        "created_at": ts,
        "delivered_at": None,
        "attempt_count": 0,
        "last_error": None,
    }
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        stmt = (
            pg_insert(AdminAuditOutbox)
            .values(**values)
            .on_conflict_do_nothing(
                constraint="uq_admin_audit_outbox_idempotency_key"
            )
        )
    elif dialect_name == "sqlite":
        stmt = (
            sqlite_insert(AdminAuditOutbox)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
    else:
        existing = db.execute(
            select(AdminAuditOutbox).where(
                AdminAuditOutbox.idempotency_key == values["idempotency_key"]
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        row = AdminAuditOutbox(**values)
        db.add(row)
        db.flush()
        return row

    db.execute(stmt)
    db.flush()
    return db.execute(
        select(AdminAuditOutbox).where(
            AdminAuditOutbox.idempotency_key == values["idempotency_key"]
        )
    ).scalar_one()


def persist_rejected_admin_audit_outbox(
    db: Session,
    *,
    idempotency_key: str,
    admin_user_id: UUID | None,
    conflict_id: UUID,
    provider: str,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    outcome: str,
    resolution_notes: str | None,
    refund_id: UUID | None = None,
    error_classification: str | None = None,
    occurred_at: datetime | None = None,
) -> AdminAuditOutbox:
    """
    Durably persist a rejected/error administrative attempt to AdminAuditOutbox in its
    own transaction after the financial attempt has rolled back cleanly.
    """
    outbox = enqueue_admin_audit_outbox_in_tx(
        db,
        idempotency_key=idempotency_key,
        admin_user_id=admin_user_id,
        conflict_id=conflict_id,
        provider=provider,
        action_type=action_type,
        previous_status=previous_status,
        resulting_status=resulting_status,
        outcome=outcome,
        resolution_notes=resolution_notes,
        refund_id=refund_id,
        error_classification=error_classification,
        occurred_at=occurred_at,
    )
    db.commit()
    db.refresh(outbox)
    return outbox


def deliver_admin_audit_outbox_event(
    db: Session,
    *,
    outbox_id: UUID,
) -> bool:
    """
    Deliver one durable AdminAuditOutbox entry into ReconciliationLog idempotently.

    Follows canonical lock order (PaymentCaptureConflict -> AdminAuditOutbox) so concurrent
    deliveries or workers cannot deadlock and at most one ReconciliationLog entry is created
    per idempotency_key. Returns True if a new ReconciliationLog row was committed, False if
    already delivered or replayed.
    """
    conflict_id = db.execute(
        select(AdminAuditOutbox.conflict_id).where(AdminAuditOutbox.id == outbox_id)
    ).scalar_one_or_none()
    if conflict_id is None:
        db.rollback()
        return False

    db.execute(
        select(PaymentCaptureConflict.id)
        .where(PaymentCaptureConflict.id == conflict_id)
        .with_for_update()
    ).scalar_one_or_none()

    outbox = db.execute(
        select(AdminAuditOutbox)
        .where(AdminAuditOutbox.id == outbox_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if outbox is None or outbox.delivered_at is not None:
        db.rollback()
        return False

    inserted = record_admin_conflict_action_audit(
        db,
        admin_user_id=outbox.admin_user_id,
        conflict_id=outbox.conflict_id,
        provider=outbox.provider,
        action_type=outbox.action_type,
        previous_status=outbox.previous_status,
        resulting_status=outbox.resulting_status,
        resolution_notes=outbox.resolution_notes,
        result=outbox.outcome,
        refund_id=outbox.refund_id,
        error_classification=outbox.error_classification,
        idempotency_key=outbox.idempotency_key,
        occurred_at=outbox.occurred_at,
        commit=False,
    )
    outbox.attempt_count = int(outbox.attempt_count or 0) + 1
    outbox.delivered_at = datetime.now(timezone.utc)
    outbox.last_error = None
    db.commit()
    return inserted


def _record_outbox_delivery_failure(
    db: Session,
    *,
    outbox_id: UUID,
    error: Exception,
) -> tuple[str, dict[str, Any] | None]:
    """Best-effort update of attempt_count/last_error on a failed outbox delivery."""
    safe_err = _sanitize_audit_summary(f"{type(error).__name__}: {error}") or type(
        error
    ).__name__
    action_type = "admin_conflict_audit"
    payload_extra: dict[str, Any] | None = None
    try:
        conflict_id = db.execute(
            select(AdminAuditOutbox.conflict_id).where(AdminAuditOutbox.id == outbox_id)
        ).scalar_one_or_none()
        if conflict_id is not None:
            db.execute(
                select(PaymentCaptureConflict.id)
                .where(PaymentCaptureConflict.id == conflict_id)
                .with_for_update()
            ).scalar_one_or_none()
        outbox = db.execute(
            select(AdminAuditOutbox)
            .where(AdminAuditOutbox.id == outbox_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if outbox is not None:
            action_type = outbox.action_type
            if outbox.delivered_at is None:
                outbox.attempt_count = int(outbox.attempt_count or 0) + 1
                outbox.last_error = safe_err[:500]
            payload_extra = {
                "outbox_id": str(outbox.id),
                "admin_user_id": (
                    str(outbox.admin_user_id) if outbox.admin_user_id else None
                ),
                "conflict_id": str(outbox.conflict_id),
                "provider": outbox.provider,
                "action_type": outbox.action_type,
                "previous_status": outbox.previous_status,
                "resulting_status": outbox.resulting_status,
                "resolution_notes": outbox.resolution_notes,
                "result": outbox.outcome,
                "refund_id": str(outbox.refund_id) if outbox.refund_id else None,
                "error_classification": outbox.error_classification,
                "idempotency_key": outbox.idempotency_key,
                "occurred_at": outbox.occurred_at.isoformat(),
            }
            db.commit()
        else:
            db.rollback()
    except Exception:
        db.rollback()
    return action_type, payload_extra


def _deliver_outbox_event_safely(
    db: Session,
    *,
    outbox_id: UUID,
    fallback_action: str = "admin_conflict_audit",
) -> str:
    """
    Attempt outbox delivery without failing the caller's already-committed financial operation.
    Delegates through _record_audit_safely so structured logging, failure metrics, and audit
    reconstruction remain consistent across live requests and background workers.
    Returns 'delivered', 'already_delivered', or 'failed'.
    """
    outbox = db.execute(
        select(AdminAuditOutbox).where(AdminAuditOutbox.id == outbox_id)
    ).scalar_one_or_none()
    if outbox is None or outbox.delivered_at is not None:
        db.rollback()
        return "already_delivered"

    admin_user_id = outbox.admin_user_id
    conflict_id = outbox.conflict_id
    provider = outbox.provider or "razorpay"
    action_type = outbox.action_type or fallback_action
    previous_status = outbox.previous_status
    resulting_status = outbox.resulting_status
    resolution_notes = outbox.resolution_notes
    outcome = outbox.outcome
    refund_id = outbox.refund_id
    error_classification = outbox.error_classification
    idempotency_key = outbox.idempotency_key
    occurred_at = outbox.occurred_at
    db.rollback()

    status_out: list[str] = []
    _record_audit_safely(
        db,
        admin_user_id=admin_user_id,
        conflict_id=conflict_id,
        provider=provider,
        action_type=action_type,
        previous_status=previous_status,
        resulting_status=resulting_status,
        resolution_notes=resolution_notes,
        result=outcome,
        refund_id=refund_id,
        error_classification=error_classification,
        idempotency_key=idempotency_key,
        occurred_at=occurred_at,
        outbox_id=outbox_id,
        _delivery_status=status_out,
    )
    return status_out[0] if status_out else "delivered"


def process_pending_admin_audit_outbox(
    db: Session,
    *,
    batch_size: int = 50,
    stop_event: threading.Event | None = None,
) -> dict[str, int]:
    """
    Drain undelivered AdminAuditOutbox entries into ReconciliationLog in chronological order.
    Each event executes in its own isolated transaction so one transient error cannot block
    earlier or subsequent outbox events.
    """
    pending_ids = (
        db.execute(
            select(AdminAuditOutbox.id)
            .where(AdminAuditOutbox.delivered_at.is_(None))
            .order_by(AdminAuditOutbox.occurred_at.asc(), AdminAuditOutbox.id.asc())
            .limit(max(1, batch_size))
        )
        .scalars()
        .all()
    )
    db.rollback()

    counts = {
        "scanned": 0,
        "delivered": 0,
        "already_delivered": 0,
        "failed": 0,
    }
    for outbox_id in pending_ids:
        if stop_event is not None and stop_event.is_set():
            break
        counts["scanned"] += 1
        status_key = _deliver_outbox_event_safely(db, outbox_id=outbox_id)
        counts[status_key] += 1
    return counts


def get_admin_audit_outbox_counts(db: Session) -> dict[str, int]:
    """Return durable admin audit outbox backlog/delivery metrics for monitoring & Prometheus."""
    pending = (
        db.execute(
            select(func.count(AdminAuditOutbox.id)).where(
                AdminAuditOutbox.delivered_at.is_(None)
            )
        ).scalar_one()
        or 0
    )
    failed_deliveries = (
        db.execute(
            select(func.count(AdminAuditOutbox.id)).where(
                AdminAuditOutbox.delivered_at.is_(None),
                AdminAuditOutbox.attempt_count > 0,
            )
        ).scalar_one()
        or 0
    )
    delivered = (
        db.execute(
            select(func.count(AdminAuditOutbox.id)).where(
                AdminAuditOutbox.delivered_at.is_not(None)
            )
        ).scalar_one()
        or 0
    )
    return {
        "pending_admin_audits": int(pending),
        "failed_admin_audit_deliveries": int(failed_deliveries),
        "delivered_admin_audits": int(delivered),
    }


def retry_admin_conflict_audit(db: Session, audit_payload: dict | UUID) -> bool:
    """
    Idempotently retry persisting an admin conflict audit record from either an
    AdminAuditOutbox ID or a reconstruction dictionary payload.
    """
    if isinstance(audit_payload, UUID):
        return deliver_admin_audit_outbox_event(db, outbox_id=audit_payload)

    idem_key = audit_payload.get("idempotency_key")
    inserted = record_admin_conflict_action_audit(
        db,
        admin_user_id=audit_payload["admin_user_id"],
        conflict_id=audit_payload["conflict_id"],
        provider=audit_payload["provider"],
        action_type=audit_payload["action_type"],
        previous_status=audit_payload.get("previous_status"),
        resulting_status=audit_payload.get("resulting_status"),
        resolution_notes=audit_payload.get("resolution_notes"),
        result=audit_payload["result"],
        refund_id=audit_payload.get("refund_id"),
        error_classification=audit_payload.get("error_classification"),
        idempotency_key=idem_key,
        occurred_at=audit_payload.get("occurred_at"),
    )
    if idem_key:
        outbox = db.execute(
            select(AdminAuditOutbox).where(
                AdminAuditOutbox.idempotency_key == idem_key,
                AdminAuditOutbox.delivered_at.is_(None),
            )
        ).scalar_one_or_none()
        if outbox is not None:
            outbox.delivered_at = datetime.now(timezone.utc)
            outbox.attempt_count = int(outbox.attempt_count or 0) + 1
            outbox.last_error = None
            db.commit()
    return inserted


def _read_conflict_snapshot(
    db: Session, *, conflict_id: UUID
) -> tuple[str, str, UUID | None] | None:
    row = db.execute(
        select(
            PaymentCaptureConflict.status,
            PaymentCaptureConflict.provider,
            PaymentCaptureConflict.recovery_refund_id,
        ).where(PaymentCaptureConflict.id == conflict_id)
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2]


def recover_conflict_via_admin_api(
    db: Session,
    *,
    conflict_id: UUID,
    actor_user: User,
    resolution_notes: str,
) -> dict:
    """Execute Option A recovery via the canonical service and record durable admin action audit."""
    safe_notes = _sanitize_audit_summary(resolution_notes) or "Admin recovery"
    pre_snap = _read_conflict_snapshot(db, conflict_id=conflict_id)
    occurred_at = datetime.now(timezone.utc)
    idem_key = f"recover:recovered:{conflict_id}"
    outbox_ids: list[UUID] = []

    def _enqueue_recovery_outbox(tx_db: Session, result_payload: dict) -> None:
        outbox = enqueue_admin_audit_outbox_in_tx(
            tx_db,
            idempotency_key=idem_key,
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=(pre_snap[1] if pre_snap else None) or "razorpay",
            action_type="admin_recover",
            previous_status=pre_snap[0] if pre_snap else "open",
            resulting_status=result_payload["conflict_status"],
            outcome="recovered",
            resolution_notes=resolution_notes,
            refund_id=None,
            error_classification=None,
            occurred_at=occurred_at,
        )
        outbox_ids.append(outbox.id)

    try:
        res = recover_payment_capture_conflict(
            db,
            conflict_id=conflict_id,
            actor_user=actor_user,
            resolution_notes=safe_notes,
            on_before_commit=_enqueue_recovery_outbox,
        )
    except _SAFE_GATEWAY_OR_DOMAIN_ERRORS as exc:
        db.rollback()
        live_snap = _read_conflict_snapshot(db, conflict_id=conflict_id)
        if live_snap is not None:
            reject_outbox = persist_rejected_admin_audit_outbox(
                db,
                idempotency_key=f"reject:recover:{conflict_id}:{uuid4()}",
                admin_user_id=actor_user.id,
                conflict_id=conflict_id,
                provider=live_snap[1] or "razorpay",
                action_type="admin_recover",
                previous_status=pre_snap[0] if pre_snap else live_snap[0],
                resulting_status=live_snap[0],
                outcome="recovery_rejected",
                resolution_notes=resolution_notes,
                refund_id=live_snap[2],
                error_classification=type(exc).__name__,
                occurred_at=occurred_at,
            )
            _deliver_outbox_event_safely(
                db, outbox_id=reject_outbox.id, fallback_action="admin_recover"
            )
        raise

    is_replay = bool(res.get("already_recovered"))
    target_outbox_id: UUID | None = outbox_ids[-1] if outbox_ids else None
    if target_outbox_id is None:
        existing_outbox = db.execute(
            select(AdminAuditOutbox).where(
                AdminAuditOutbox.idempotency_key == idem_key
            )
        ).scalar_one_or_none()
        if existing_outbox is None:
            winning_admin_id = res.get("resolved_by_user_id") or actor_user.id
            winning_notes = res.get("resolution_notes") or resolution_notes
            existing_outbox = persist_rejected_admin_audit_outbox(
                db,
                idempotency_key=idem_key,
                admin_user_id=winning_admin_id if is_replay else actor_user.id,
                conflict_id=conflict_id,
                provider=(pre_snap[1] if pre_snap else None) or "razorpay",
                action_type="admin_recover",
                previous_status=(
                    pre_snap[0] if pre_snap else ("recovered" if is_replay else "open")
                ),
                resulting_status=res["conflict_status"],
                outcome="recovered",
                resolution_notes=winning_notes if is_replay else resolution_notes,
                refund_id=None,
                error_classification=None,
                occurred_at=occurred_at,
            )
        target_outbox_id = existing_outbox.id
        if existing_outbox.delivered_at is not None:
            return res

    _deliver_outbox_event_safely(
        db, outbox_id=target_outbox_id, fallback_action="admin_recover"
    )
    return res


def refund_conflict_via_admin_api(
    db: Session,
    *,
    conflict_id: UUID,
    actor_user: User,
    amount: Decimal,
    resolution_notes: str,
) -> AdminConflictRefundResponse:
    """Execute Option B orphaned refund via canonical service and build sanitized response."""
    safe_notes = _sanitize_audit_summary(resolution_notes) or "Admin orphaned refund"
    pre_snap = _read_conflict_snapshot(db, conflict_id=conflict_id)
    occurred_at = datetime.now(timezone.utc)
    outbox_ids: list[UUID] = []

    def _enqueue_refund_outbox(tx_db: Session, hook_payload: dict[str, Any]) -> None:
        refund_obj: Refund = hook_payload["refund"]
        r_status = refund_obj.status
        has_prid = bool(refund_obj.provider_refund_id)
        if r_status == "processed":
            outcome = "admin_refund_processed"
        elif r_status == "failed":
            outcome = "admin_refund_failed"
        elif r_status == "processing" and not has_prid:
            outcome = "admin_refund_timeout"
        elif r_status in {"pending", "processing"}:
            outcome = "admin_refund_initiated"
        else:
            outcome = f"admin_refund_{r_status}"

        resulting_status = hook_payload.get("conflict_status") or (
            "refunded"
            if r_status == "processed"
            else (pre_snap[0] if pre_snap else "open")
        )
        outbox = enqueue_admin_audit_outbox_in_tx(
            tx_db,
            idempotency_key=f"refund:{refund_obj.id}:{outcome}",
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=refund_obj.provider or "razorpay",
            action_type="admin_refund",
            previous_status=pre_snap[0] if pre_snap else "open",
            resulting_status=resulting_status,
            outcome=outcome,
            resolution_notes=resolution_notes,
            refund_id=refund_obj.id,
            error_classification=(
                "GatewayBadRequestError" if r_status == "failed" else None
            ),
            occurred_at=occurred_at,
        )
        outbox_ids.append(outbox.id)

    try:
        refund = initiate_orphaned_capture_refund(
            db,
            conflict_id=conflict_id,
            actor_user=actor_user,
            amount=amount,
            reason=safe_notes,
            resolution_notes=safe_notes,
            on_before_commit=_enqueue_refund_outbox,
        )
    except _SAFE_GATEWAY_OR_DOMAIN_ERRORS as exc:
        db.rollback()
        live_snap = _read_conflict_snapshot(db, conflict_id=conflict_id)
        if live_snap is not None:
            active_refund_id = live_snap[2]
            if active_refund_id is None:
                try:
                    _, found_ref = get_orphaned_refund_for_conflict(
                        db, conflict_id=conflict_id
                    )
                    active_refund_id = found_ref.id
                except ValueError:
                    active_refund_id = None
            reject_outbox = persist_rejected_admin_audit_outbox(
                db,
                idempotency_key=f"reject:refund:{conflict_id}:{uuid4()}",
                admin_user_id=actor_user.id,
                conflict_id=conflict_id,
                provider=live_snap[1] or "razorpay",
                action_type="admin_refund",
                previous_status=pre_snap[0] if pre_snap else live_snap[0],
                resulting_status=live_snap[0],
                outcome="admin_refund_rejected",
                resolution_notes=resolution_notes,
                refund_id=active_refund_id,
                error_classification=type(exc).__name__,
                occurred_at=occurred_at,
            )
            _deliver_outbox_event_safely(
                db, outbox_id=reject_outbox.id, fallback_action="admin_refund"
            )
        raise

    refund_id = refund.id
    refund_status = refund.status
    refund_provider = refund.provider
    has_provider_refund_id = bool(refund.provider_refund_id)

    conflict = db.execute(
        select(PaymentCaptureConflict).where(PaymentCaptureConflict.id == conflict_id)
    ).scalar_one()

    if refund_status == "processed":
        outcome = "admin_refund_processed"
    elif refund_status == "failed":
        outcome = "admin_refund_failed"
    elif refund_status == "processing" and not has_provider_refund_id:
        outcome = "admin_refund_timeout"
    elif refund_status in {"pending", "processing"}:
        outcome = "admin_refund_initiated"
    else:
        outcome = f"admin_refund_{refund_status}"

    target_outbox_id = outbox_ids[-1] if outbox_ids else None
    if target_outbox_id is None:
        outbox = persist_rejected_admin_audit_outbox(
            db,
            idempotency_key=f"refund:{refund_id}:{outcome}",
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=refund_provider,
            action_type="admin_refund",
            previous_status=pre_snap[0] if pre_snap else "open",
            resulting_status=conflict.status,
            outcome=outcome,
            resolution_notes=resolution_notes,
            refund_id=refund_id,
            error_classification=(
                "GatewayBadRequestError" if refund_status == "failed" else None
            ),
            occurred_at=occurred_at,
        )
        target_outbox_id = outbox.id

    _deliver_outbox_event_safely(
        db, outbox_id=target_outbox_id, fallback_action="admin_refund"
    )

    conflict_fresh = db.execute(
        select(PaymentCaptureConflict).where(PaymentCaptureConflict.id == conflict_id)
    ).scalar_one()
    refund_fresh = db.execute(
        select(Refund).where(Refund.id == refund_id)
    ).scalar_one()
    return to_admin_conflict_refund_response(conflict_fresh, refund_fresh)


def sync_conflict_refund_via_admin_api(
    db: Session,
    *,
    conflict_id: UUID,
    actor_user: User,
) -> AdminConflictRefundResponse:
    """Synchronize the exact conflict-scoped orphaned refund without resubmitting."""
    conflict_before, target_refund = get_orphaned_refund_for_conflict(
        db, conflict_id=conflict_id
    )
    prev_status = conflict_before.status
    target_refund_id = target_refund.id
    target_provider = target_refund.provider
    prior_notes = conflict_before.resolution_notes
    occurred_at = datetime.now(timezone.utc)
    outbox_ids: list[UUID] = []

    def _enqueue_sync_outbox(tx_db: Session, hook_payload: dict[str, Any]) -> None:
        refund_obj: Refund = hook_payload["refund"]
        s_status = refund_obj.status
        norm_outcome = (
            "admin_sync_processing"
            if s_status in {"pending", "processing"}
            else f"admin_sync_{s_status}"
        )
        outbox = enqueue_admin_audit_outbox_in_tx(
            tx_db,
            idempotency_key=f"sync:{refund_obj.id}:{norm_outcome}",
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=refund_obj.provider or target_provider or "razorpay",
            action_type="admin_refund_sync",
            previous_status=prev_status,
            resulting_status=hook_payload.get("conflict_status") or prev_status,
            outcome=norm_outcome,
            resolution_notes=hook_payload.get("resolution_notes") or prior_notes,
            refund_id=refund_obj.id,
            error_classification=(
                "GatewayRefundFailed" if s_status == "failed" else None
            ),
            occurred_at=occurred_at,
        )
        outbox_ids.append(outbox.id)

    try:
        synced_refund = sync_orphaned_capture_refund(
            db,
            refund_id=target_refund_id,
            actor_user=actor_user,
            on_before_commit=_enqueue_sync_outbox,
        )
    except _SAFE_GATEWAY_OR_DOMAIN_ERRORS as exc:
        db.rollback()
        live_snap = _read_conflict_snapshot(db, conflict_id=conflict_id)
        err_outbox = persist_rejected_admin_audit_outbox(
            db,
            idempotency_key=f"error:sync:{conflict_id}:{uuid4()}",
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=(live_snap[1] if live_snap else target_provider) or "razorpay",
            action_type="admin_refund_sync",
            previous_status=prev_status,
            resulting_status=live_snap[0] if live_snap else prev_status,
            outcome="admin_sync_error",
            resolution_notes=prior_notes,
            refund_id=target_refund_id,
            error_classification=type(exc).__name__,
            occurred_at=occurred_at,
        )
        _deliver_outbox_event_safely(
            db, outbox_id=err_outbox.id, fallback_action="admin_refund_sync"
        )
        raise

    synced_id = synced_refund.id
    synced_status = synced_refund.status
    synced_provider = synced_refund.provider
    conflict_after = db.execute(
        select(PaymentCaptureConflict).where(PaymentCaptureConflict.id == conflict_id)
    ).scalar_one()
    norm_sync_outcome = (
        "admin_sync_processing"
        if synced_status in {"pending", "processing"}
        else f"admin_sync_{synced_status}"
    )

    target_outbox_id = outbox_ids[-1] if outbox_ids else None
    if target_outbox_id is None:
        outbox = persist_rejected_admin_audit_outbox(
            db,
            idempotency_key=f"sync:{synced_id}:{norm_sync_outcome}",
            admin_user_id=actor_user.id,
            conflict_id=conflict_id,
            provider=synced_provider,
            action_type="admin_refund_sync",
            previous_status=prev_status,
            resulting_status=conflict_after.status,
            outcome=norm_sync_outcome,
            resolution_notes=conflict_after.resolution_notes,
            refund_id=synced_id,
            error_classification=(
                "GatewayRefundFailed" if synced_status == "failed" else None
            ),
            occurred_at=occurred_at,
        )
        target_outbox_id = outbox.id

    _deliver_outbox_event_safely(
        db, outbox_id=target_outbox_id, fallback_action="admin_refund_sync"
    )

    conflict_fresh = db.execute(
        select(PaymentCaptureConflict).where(PaymentCaptureConflict.id == conflict_id)
    ).scalar_one()
    refund_fresh = db.execute(
        select(Refund).where(Refund.id == synced_id)
    ).scalar_one()
    return to_admin_conflict_refund_response(conflict_fresh, refund_fresh)

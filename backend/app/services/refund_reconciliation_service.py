from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.payment import Payment
from app.models.refund import Refund
from app.services.payment_gateway import (
    _extract_gateway_refund_receipt,
    fetch_razorpay_payment_refunds,
    fetch_razorpay_refund,
    match_razorpay_refund_by_receipt,
)
from app.services.reconciliation_log_service import create_reconciliation_log
from app.services.refund_service import (
    _lock_refund_hierarchy_with_conflicts,
    finalize_processed_refund,
    handle_failed_refund,
    resolve_refund_gateway_payment_id,
)


def _reconcile_missing_provider_refund_id(
    db: Session,
    *,
    refund_id,
    order_id,
    payment_id,
    return_id,
    hint_provider_payment_id: str | None,
    hint_refund_number: str,
    lock_capture_conflicts: bool = False,
) -> dict:
    """
    Recover a marketplace Refund in 'processing' status whose provider_refund_id is NULL
    by fetching refunds for the parent Payment's provider_payment_id and matching strictly
    by unique receipt/refund_number (never by amount alone).
    """
    if not hint_provider_payment_id:
        raise ValueError("Razorpay payment ID missing")

    # End read transaction before external Razorpay network I/O.
    db.rollback()

    gateway_refunds = fetch_razorpay_payment_refunds(hint_provider_payment_id)

    try:
        matched = match_razorpay_refund_by_receipt(
            gateway_refunds,
            refund_number=hint_refund_number,
            provider_payment_id=hint_provider_payment_id,
        )
    except ValueError as exc:
        # Multiple matches sharing receipt: lock canonically, record mismatch, require manual resolution.
        order, _, _, _, _, refund = _lock_refund_hierarchy_with_conflicts(
            db,
            order_id=order_id,
            return_id=return_id,
            payment_id=payment_id,
            refund_id=refund_id,
            lock_capture_conflicts=lock_capture_conflicts,
        )
        if order is None or refund is None:
            raise ValueError("Refund not found")
        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=refund.status,
            gateway_status="multiple_matches",
            resulting_status=refund.status,
            result="mismatch",
            error=str(exc),
        )
        db.flush()
        return {
            "result": "mismatch",
            "message": "Multiple gateway refunds matched refund receipt; manual resolution required",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "reconciliation_required": True,
        }

    # Pre-validate matched gateway payload before acquiring DB locks if a match exists.
    gateway_status: str | None = None
    gateway_refund_id: str | None = None
    if matched is not None:
        gateway_refund_id = matched.get("id")
        gateway_status = matched.get("status")
        if not gateway_refund_id:
            raise ValueError("Gateway refund ID missing")
        if gateway_status not in {"pending", "processed", "failed"}:
            raise ValueError("Unknown refund status from gateway")

    # Phase 3: Reacquire canonical locks with populate_existing=True & revalidate live DB state.
    order, seller_orders, _, payment, locked_conflicts, refund = (
        _lock_refund_hierarchy_with_conflicts(
            db,
            order_id=order_id,
            return_id=return_id,
            payment_id=payment_id,
            refund_id=refund_id,
            lock_capture_conflicts=lock_capture_conflicts,
        )
    )
    if order is None:
        raise ValueError("Associated order not found")
    if payment is None:
        raise ValueError("Associated payment not found")
    if refund is None:
        raise ValueError("Refund not found")

    previous_status = refund.status

    # Concurrent webhook/sync may have already reached a terminal state while HTTP call ran.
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
            create_reconciliation_log(
                db=db,
                entity_type="refund",
                entity_id=refund.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status="processed",
                resulting_status=refund.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Refund already reconciled",
                "refund_id": str(refund.id),
                "status": refund.status,
            }
        if refund.status == "failed":
            handle_failed_refund(
                db,
                order=order,
                seller_orders=seller_orders,
                payment=payment,
                refund=refund,
                gateway_payload=None,
                capture_conflicts=locked_conflicts,
            )
            create_reconciliation_log(
                db=db,
                entity_type="refund",
                entity_id=refund.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status="failed",
                resulting_status=refund.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Refund already reconciled",
                "refund_id": str(refund.id),
                "status": refund.status,
            }

        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=None,
            resulting_status=refund.status,
            result="unchanged",
        )
        return {
            "result": "unchanged",
            "message": "No matching gateway refund found yet; preserving processing status",
            "refund_id": str(refund.id),
            "local_status": refund.status,
        }

    # Matched one provider refund: strictly revalidate payment, amount, currency, and receipt.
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

    # Recover missing provider_refund_id.
    refund.provider_refund_id = gateway_refund_id

    if refund.status in {"processed", "failed"}:
        if refund.status == gateway_status:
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
            else:
                handle_failed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
            create_reconciliation_log(
                db=db,
                entity_type="refund",
                entity_id=refund.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status=gateway_status,
                resulting_status=refund.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Refund already reconciled",
                "refund_id": str(refund.id),
                "status": refund.status,
            }

        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="mismatch",
        )
        return {
            "result": "mismatch",
            "message": "Terminal refund status preserved",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }

    if gateway_status == "pending":
        refund.speed_requested = matched.get("speed_requested", refund.speed_requested)
        refund.speed_processed = matched.get("speed_processed")
        refund.gateway_response = matched
        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="unchanged",
        )
        db.flush()
        return {
            "result": "unchanged",
            "message": "Gateway refund ID recovered; refund is still pending at gateway",
            "refund_id": str(refund.id),
            "provider_refund_id": refund.provider_refund_id,
            "local_status": refund.status,
            "gateway_status": gateway_status,
        }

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
    else:
        handle_failed_refund(
            db,
            order=order,
            seller_orders=seller_orders,
            payment=payment,
            refund=refund,
            gateway_payload=matched,
            capture_conflicts=locked_conflicts,
        )

    create_reconciliation_log(
        db=db,
        entity_type="refund",
        entity_id=refund.id,
        provider="razorpay",
        previous_status=previous_status,
        gateway_status=gateway_status,
        resulting_status=refund.status,
        result="reconciled",
    )
    db.flush()

    return {
        "result": "reconciled",
        "message": "Refund reconciled and gateway refund ID recovered",
        "refund_id": str(refund.id),
        "provider_refund_id": refund.provider_refund_id,
        "local_status": refund.status,
        "gateway_status": gateway_status,
        "payment_status": payment.status,
        "order_payment_status": order.payment_status,
    }


def reconcile_refund(
    db: Session,
    refund_id,
) -> dict:
    """
    Reconcile one local refund against Razorpay without holding DB locks across gateway I/O.

    Phase 1: Lock-free scalar projection + close read snapshot (db.rollback()).
    Phase 2: Fetch gateway refund status outside DB locks (recovering missing marketplace
             provider_refund_id via exact payment receipt matching when eligible).
    Phase 3: Lock Order -> SellerOrders (id ASC) -> Return (id ASC) -> Payment (id ASC) -> Refund (id ASC)
             using populate_existing=True, revalidate live DB state, and converge canonically.
    """
    # ------------------------------------------------------------------
    # Phase 1: Lock-free scalar projection
    # ------------------------------------------------------------------
    refund_hint = db.execute(
        select(
            Refund.id,
            Refund.provider,
            Refund.provider_refund_id,
            Refund.refund_number,
            Refund.status,
            Refund.return_id,
            Refund.payment_id,
            Refund.provider_payment_id.label("refund_provider_payment_id"),
            Refund.is_orphaned_capture_refund,
            Payment.order_id,
            Payment.provider_payment_id,
            Order.business_id.label("order_business_id"),
        )
        .join(Payment, Payment.id == Refund.payment_id)
        .join(Order, Order.id == Payment.order_id)
        .where(Refund.id == refund_id)
    ).one_or_none()

    if refund_hint is None:
        raise ValueError("Refund not found")

    if refund_hint.provider != "razorpay":
        raise ValueError("Unsupported refund provider")

    is_orphaned_hint = bool(refund_hint.is_orphaned_capture_refund)
    effective_hint_payment_id = (
        refund_hint.refund_provider_payment_id
        if is_orphaned_hint
        else refund_hint.provider_payment_id
    )

    if not refund_hint.provider_refund_id:
        if (
            refund_hint.order_business_id is None
            and refund_hint.status == "processing"
        ):
            return _reconcile_missing_provider_refund_id(
                db,
                refund_id=refund_hint.id,
                order_id=refund_hint.order_id,
                payment_id=refund_hint.payment_id,
                return_id=refund_hint.return_id,
                hint_provider_payment_id=effective_hint_payment_id,
                hint_refund_number=refund_hint.refund_number,
                lock_capture_conflicts=is_orphaned_hint,
            )
        raise ValueError("Razorpay refund ID missing")

    gateway_refund_id = refund_hint.provider_refund_id
    payment_id = refund_hint.payment_id
    order_id = refund_hint.order_id
    return_id = refund_hint.return_id

    # End the read transaction before external Razorpay API I/O.
    db.rollback()

    # ------------------------------------------------------------------
    # Phase 2: Fetch gateway refund outside DB locks
    # ------------------------------------------------------------------
    gateway_response = fetch_razorpay_refund(gateway_refund_id)

    if gateway_response.get("id") != gateway_refund_id:
        raise ValueError("Gateway refund ID mismatch")

    gateway_status = gateway_response.get("status")
    if gateway_status not in {"pending", "processed", "failed"}:
        raise ValueError("Unknown refund status from gateway")

    # ------------------------------------------------------------------
    # Phase 3: Reacquire canonical locks & revalidate live DB state
    # ------------------------------------------------------------------
    order, seller_orders, _, payment, locked_conflicts, refund = (
        _lock_refund_hierarchy_with_conflicts(
            db,
            order_id=order_id,
            return_id=return_id,
            payment_id=payment_id,
            refund_id=refund_id,
            lock_capture_conflicts=is_orphaned_hint,
        )
    )
    if order is None:
        raise ValueError("Associated order not found")

    if payment is None:
        raise ValueError("Associated payment not found")

    if refund is None:
        raise ValueError("Refund not found")

    if refund.provider_refund_id != gateway_refund_id:
        raise ValueError("Refund reference changed")

    expected_gateway_payment_id = resolve_refund_gateway_payment_id(
        payment=payment, refund=refund
    )
    if gateway_response.get("payment_id") != expected_gateway_payment_id:
        raise ValueError("Gateway payment does not match internal payment")

    expected_paise = int(
        (Decimal(str(refund.amount)) * Decimal("100")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if int(gateway_response.get("amount", -1)) != expected_paise:
        raise ValueError("Refund amount mismatch")

    if gateway_response.get("currency") != refund.currency:
        raise ValueError("Refund currency mismatch")

    gw_receipt = _extract_gateway_refund_receipt(gateway_response)
    if (
        gw_receipt is not None
        and gw_receipt.upper() != refund.refund_number.strip().upper()
    ):
        raise ValueError("Gateway refund receipt mismatch")

    previous_status = refund.status

    # Never overwrite a terminal refund status.
    if refund.status in {"processed", "failed"}:
        if refund.status == gateway_status:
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
            else:
                handle_failed_refund(
                    db,
                    order=order,
                    seller_orders=seller_orders,
                    payment=payment,
                    refund=refund,
                    gateway_payload=None,
                    capture_conflicts=locked_conflicts,
                )
            create_reconciliation_log(
                db=db,
                entity_type="refund",
                entity_id=refund.id,
                provider="razorpay",
                previous_status=previous_status,
                gateway_status=gateway_status,
                resulting_status=refund.status,
                result="unchanged",
            )
            return {
                "result": "unchanged",
                "message": "Refund already reconciled",
                "refund_id": str(refund.id),
                "status": refund.status,
            }

        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="mismatch",
        )
        return {
            "result": "mismatch",
            "message": "Terminal refund status preserved",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "gateway_status": gateway_status,
            "reconciliation_required": True,
        }

    # Keep processing/pending refunds untouched while gateway still reports pending.
    if gateway_status == "pending":
        create_reconciliation_log(
            db=db,
            entity_type="refund",
            entity_id=refund.id,
            provider="razorpay",
            previous_status=previous_status,
            gateway_status=gateway_status,
            resulting_status=refund.status,
            result="unchanged",
        )
        return {
            "result": "unchanged",
            "message": "Refund is still pending at gateway",
            "refund_id": str(refund.id),
            "local_status": refund.status,
            "gateway_status": gateway_status,
        }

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
    else:
        handle_failed_refund(
            db,
            order=order,
            seller_orders=seller_orders,
            payment=payment,
            refund=refund,
            gateway_payload=gateway_response,
            capture_conflicts=locked_conflicts,
        )

    create_reconciliation_log(
        db=db,
        entity_type="refund",
        entity_id=refund.id,
        provider="razorpay",
        previous_status=previous_status,
        gateway_status=gateway_status,
        resulting_status=refund.status,
        result="reconciled",
    )
    db.flush()

    return {
        "result": "reconciled",
        "message": "Refund reconciled successfully",
        "refund_id": str(refund.id),
        "local_status": refund.status,
        "gateway_status": gateway_status,
        "payment_status": payment.status,
        "order_payment_status": order.payment_status,
    }

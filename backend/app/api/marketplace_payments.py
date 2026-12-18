from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.payment import (
    GuestPaymentInitiateRequest,
    GuestPaymentOrderRequest,
    GuestPaymentVerificationRequest,
    PaymentCreate,
    PaymentResponse,
    PaymentVerificationRequest,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.payment_service import (
    PaymentCaptureConflictError,
    create_marketplace_razorpay_order,
    initiate_marketplace_payment,
    list_marketplace_order_payments,
    verify_marketplace_payment,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Payments"],
)


def _http_error_for_value_error(exc: ValueError) -> HTTPException:
    msg = str(exc)
    if isinstance(exc, PaymentCaptureConflictError):
        code = status.HTTP_409_CONFLICT
    elif "not found" in msg.lower():
        code = status.HTTP_404_NOT_FOUND
    else:
        code = status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=msg)


@router.post(
    "/orders/{order_id}/payments",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_customer_marketplace_payment(
    order_id: UUID,
    payload: PaymentCreate,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Initiate a payment for the authenticated customer's marketplace order."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return initiate_marketplace_payment(
            db,
            order_id=order_id,
            customer_id=customer.id,
            provider=payload.provider,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.get("/orders/{order_id}/payments", response_model=list[PaymentResponse])
def get_customer_marketplace_order_payments(
    order_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """List payment attempts for the authenticated customer's marketplace order."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return list_marketplace_order_payments(
            db, order_id=order_id, customer_id=customer.id
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post("/payments/{payment_id}/razorpay-order")
def create_customer_razorpay_order(
    payment_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Create a Razorpay order for the authenticated customer's payment."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return create_marketplace_razorpay_order(
            db,
            payment_id=payment_id,
            customer_id=customer.id,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post("/payments/{payment_id}/verify")
def verify_customer_marketplace_payment(
    payment_id: UUID,
    payload: PaymentVerificationRequest,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Verify a Razorpay payment synchronously for the authenticated customer."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        payment = verify_marketplace_payment(
            db,
            payment_id=payment_id,
            customer_id=customer.id,
            razorpay_payment_id=payload.razorpay_payment_id,
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_signature=payload.razorpay_signature,
        )
        return {
            "message": "Payment verification completed",
            "payment_id": payment.id,
            "payment_number": payment.payment_number,
            "status": payment.status,
        }
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/payments",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def create_guest_marketplace_payment(
    order_number: str,
    payload: GuestPaymentInitiateRequest,
    db: Session = Depends(get_db),
):
    """Initiate a payment for a guest marketplace order verified by order_number + email."""
    try:
        return initiate_marketplace_payment(
            db,
            guest_order_number=order_number,
            guest_email=str(payload.customer_email),
            provider=payload.provider,
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/payments/{payment_id}/guest-razorpay-order",
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def create_guest_razorpay_order(
    payment_id: UUID,
    payload: GuestPaymentOrderRequest,
    db: Session = Depends(get_db),
):
    """Create a Razorpay order for a guest marketplace payment."""
    try:
        return create_marketplace_razorpay_order(
            db,
            payment_id=payment_id,
            guest_order_number=payload.order_number,
            guest_email=str(payload.customer_email),
        )
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/payments/{payment_id}/guest-verify",
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def verify_guest_marketplace_payment(
    payment_id: UUID,
    payload: GuestPaymentVerificationRequest,
    db: Session = Depends(get_db),
):
    """Verify a Razorpay payment synchronously for a guest marketplace order."""
    try:
        payment = verify_marketplace_payment(
            db,
            payment_id=payment_id,
            guest_order_number=payload.order_number,
            guest_email=str(payload.customer_email),
            razorpay_payment_id=payload.razorpay_payment_id,
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_signature=payload.razorpay_signature,
        )
        return {
            "message": "Payment verification completed",
            "payment_id": payment.id,
            "payment_number": payment.payment_number,
            "status": payment.status,
        }
    except ValueError as exc:
        raise _http_error_for_value_error(exc)

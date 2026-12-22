from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.core.config import settings
from app.core.rate_limit import rate_limit_guest_lookup
from app.database.dependencies import get_db
from app.models.payment import Payment
from app.models.user import User
from app.schemas.payment import (
    GuestPaymentInitiateRequest,
    GuestPaymentLookupRequest,
    GuestPaymentOrderRequest,
    GuestPaymentVerificationRequest,
    PaymentCreate,
    PaymentResponse,
    PaymentVerificationRequest,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer
from app.services.payment_service import (
    PaymentCaptureConflictError,
    PaymentStateConflictError,
    create_marketplace_razorpay_order,
    initiate_marketplace_payment,
    list_marketplace_order_payments,
    lookup_guest_marketplace_order_payments,
    resume_or_initiate_marketplace_payment,
    verify_marketplace_payment,
)

router = APIRouter(
    prefix="/marketplace",
    tags=["Marketplace Payments"],
)


def _serialize_payment(payment: Payment) -> dict:
    return {
        "id": payment.id,
        "order_id": payment.order_id,
        "business_id": payment.business_id,
        "store_id": payment.store_id,
        "payment_number": payment.payment_number,
        "provider": payment.provider,
        "provider_order_id": payment.provider_order_id,
        "provider_payment_id": payment.provider_payment_id,
        "razorpay_key_id": (
            settings.RAZORPAY_KEY_ID if payment.provider == "razorpay" else None
        ),
        "amount": payment.amount,
        "currency": payment.currency,
        "status": payment.status,
        "payment_method": payment.payment_method,
        "failure_reason": payment.failure_reason,
    }


def _http_error_for_value_error(exc: ValueError) -> HTTPException:
    msg = str(exc)
    if isinstance(exc, (PaymentCaptureConflictError, PaymentStateConflictError)):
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
        payment = initiate_marketplace_payment(
            db,
            order_id=order_id,
            customer_id=customer.id,
            provider=payload.provider,
        )
        return _serialize_payment(payment)
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/{order_id}/payments/resume",
    response_model=PaymentResponse,
)
def resume_customer_marketplace_payment(
    order_id: UUID,
    payload: PaymentCreate,
    response: Response,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Resume a valid pending/initiated payment or create a new retry attempt after failure."""
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        payment, resumed = resume_or_initiate_marketplace_payment(
            db,
            order_id=order_id,
            customer_id=customer.id,
            provider=payload.provider,
        )
        response.status_code = status.HTTP_200_OK if resumed else status.HTTP_201_CREATED
        return _serialize_payment(payment)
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
        payments = list_marketplace_order_payments(
            db, order_id=order_id, customer_id=customer.id
        )
        return [_serialize_payment(p) for p in payments]
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post("/payments/{payment_id}/razorpay-order")
def create_customer_razorpay_order(
    payment_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Create or safely resume a Razorpay order for the authenticated customer's payment."""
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
        payment = initiate_marketplace_payment(
            db,
            guest_order_number=order_number,
            guest_email=str(payload.customer_email),
            provider=payload.provider,
        )
        return _serialize_payment(payment)
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/payments/resume",
    response_model=PaymentResponse,
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def resume_guest_marketplace_payment(
    order_number: str,
    payload: GuestPaymentInitiateRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    """Resume a valid pending/initiated guest payment or create a new retry attempt after failure."""
    try:
        payment, resumed = resume_or_initiate_marketplace_payment(
            db,
            guest_order_number=order_number,
            guest_email=str(payload.customer_email),
            provider=payload.provider,
        )
        response.status_code = status.HTTP_200_OK if resumed else status.HTTP_201_CREATED
        return _serialize_payment(payment)
    except ValueError as exc:
        raise _http_error_for_value_error(exc)


@router.post(
    "/orders/guest/{order_number}/payments/lookup",
    response_model=list[PaymentResponse],
    dependencies=[Depends(rate_limit_guest_lookup)],
)
def guest_order_payments_lookup(
    order_number: str,
    payload: GuestPaymentLookupRequest,
    db: Session = Depends(get_db),
):
    """Read-only guest payment lookup verified by order_number + normalized email."""
    try:
        payments = lookup_guest_marketplace_order_payments(
            db,
            order_number=order_number,
            customer_email=str(payload.customer_email),
        )
        return [_serialize_payment(p) for p in payments]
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
    """Create or safely resume a Razorpay order for a guest marketplace payment."""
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

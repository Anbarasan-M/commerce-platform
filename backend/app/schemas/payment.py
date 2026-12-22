from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.schemas.pagination import PaginatedResponse


class PaymentCreate(BaseModel):
    provider: str = Field(default="razorpay", min_length=1, max_length=50)


class GuestPaymentInitiateRequest(BaseModel):
    provider: str = Field(default="razorpay", min_length=1, max_length=50)
    customer_email: EmailStr


class GuestPaymentOrderRequest(BaseModel):
    order_number: str = Field(min_length=3, max_length=50)
    customer_email: EmailStr


class GuestPaymentLookupRequest(BaseModel):
    customer_email: EmailStr


class PaymentResponse(BaseModel):
    id: UUID
    order_id: UUID
    business_id: UUID | None = None
    store_id: UUID | None = None
    payment_number: str
    provider: str
    provider_order_id: str | None
    provider_payment_id: str | None
    razorpay_key_id: str | None = None
    amount: Decimal
    currency: str
    status: str
    payment_method: str | None
    failure_reason: str | None = None

    model_config = ConfigDict(from_attributes=True)


class PaymentVerificationRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1, max_length=255)
    razorpay_order_id: str = Field(min_length=1, max_length=255)
    razorpay_signature: str = Field(min_length=1, max_length=255)


class GuestPaymentVerificationRequest(PaymentVerificationRequest):
    order_number: str = Field(min_length=3, max_length=50)
    customer_email: EmailStr


class PaymentListResponse(PaginatedResponse[PaymentResponse]):
    pass
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.pagination import PaginatedResponse


class PaymentCreate(BaseModel):
    provider: str = Field(default="razorpay", min_length=1, max_length=50)


class PaymentResponse(BaseModel):
    id: UUID
    order_id: UUID
    business_id: UUID
    store_id: UUID
    payment_number: str
    provider: str
    provider_order_id: str | None
    provider_payment_id: str | None
    amount: Decimal
    currency: str
    status: str
    payment_method: str | None

    model_config = ConfigDict(from_attributes=True)


class PaymentVerificationRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1, max_length=255)
    razorpay_order_id: str = Field(min_length=1, max_length=255)
    razorpay_signature: str = Field(min_length=1, max_length=255)


class PaymentListResponse(PaginatedResponse[PaymentResponse]):
    pass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.schemas.pagination import PaginatedResponse


class RefundCreate(BaseModel):
    # None means refund the entire remaining refundable balance.
    amount: Decimal | None = Field(default=None, gt=0)

    reason: str | None = Field(
        default=None,
        max_length=500,
    )

    speed_requested: Literal["normal", "optimum"] = "normal"


class AdminReturnRefundRequest(BaseModel):
    override_amount: Decimal | None = Field(default=None, gt=0)
    override_reason: str | None = Field(default=None, max_length=400)
    reason: str | None = Field(default=None, max_length=400)
    speed_requested: Literal["normal", "optimum"] = "normal"


class AdminCancellationRefundRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0)
    include_shipping: bool = True
    reason: str | None = Field(default=None, max_length=400)
    speed_requested: Literal["normal", "optimum"] = "normal"


class GuestRefundLookupRequest(BaseModel):
    customer_email: EmailStr


class RefundResponse(BaseModel):
    id: UUID
    payment_id: UUID
    order_id: UUID
    seller_order_id: UUID | None = None
    return_id: UUID | None = None
    refund_number: str
    provider: str
    provider_refund_id: str | None = None
    amount: Decimal
    commissionable_refund_amount: Decimal | None = None
    tax_refund_amount: Decimal = Decimal("0.00")
    currency: str
    status: str
    refund_type: str = "standard"
    is_orphaned_capture_refund: bool = False
    reason: str | None = None
    speed_requested: str
    speed_processed: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RefundListResponse(PaginatedResponse[RefundResponse]):
    pass
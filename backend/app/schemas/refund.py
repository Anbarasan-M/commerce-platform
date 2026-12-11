from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from app.schemas.pagination import PaginatedResponse


class RefundCreate(BaseModel):
    # None means refund the entire remaining refundable balance.
    amount: Decimal | None = Field(default=None, gt=0)

    reason: str | None = Field(
        default=None,
        max_length=500,
    )

    speed_requested: Literal["normal", "optimum"] = "normal"


class RefundResponse(BaseModel):
    id: UUID
    payment_id: UUID
    order_id: UUID
    refund_number: str
    provider: str
    provider_refund_id: str | None
    amount: Decimal
    currency: str
    status: str
    reason: str | None
    speed_requested: str
    speed_processed: str | None

    model_config = ConfigDict(from_attributes=True)


class RefundListResponse(PaginatedResponse[RefundResponse]):
    pass
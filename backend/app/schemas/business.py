from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, Field
from uuid import UUID

class BusinessCreate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    slug: str = Field(min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    business_type: str = Field(max_length=50)
    country_code: str = Field(default="IN", min_length=2, max_length=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    timezone: str = Field(default="Asia/Kolkata", max_length=50)


class BusinessResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    description: str | None
    business_type: str
    country_code: str
    currency: str
    timezone: str
    status: str
    approval_status: str
    approved_at: datetime | None = None
    rejection_reason: str | None = None
    default_commission_rate: Decimal | None = None


class SellerApproveRequest(BaseModel):
    default_commission_rate: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        le=Decimal("1"),
    )


class SellerRejectOrSuspendRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class SellerListResponse(BaseModel):
    items: list[BusinessResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
    
class BusinessUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=150)
    slug: str | None = Field(default=None, min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    business_type: str | None = Field(default=None, max_length=50)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    timezone: str | None = Field(default=None, max_length=50)
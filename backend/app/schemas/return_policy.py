from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.pagination import PaginatedResponse


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ReturnPolicyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["product", "category", "seller", "platform"]
    business_id: UUID | None = None
    category_id: UUID | None = None
    product_id: UUID | None = None
    return_window_days: int = Field(ge=0, le=3650)
    is_active: bool = True
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @model_validator(mode="after")
    def _validate_scope_and_dates(self):
        ef = _ensure_utc(self.effective_from)
        eu = _ensure_utc(self.effective_until)
        if ef is not None and eu is not None and eu <= ef:
            raise ValueError("effective_until must be after effective_from")

        if self.scope == "product":
            if self.product_id is None or self.category_id is not None or self.business_id is not None:
                raise ValueError("product scope requires product_id only")
        elif self.scope == "category":
            if self.category_id is None or self.product_id is not None or self.business_id is not None:
                raise ValueError("category scope requires category_id only")
        elif self.scope == "seller":
            if self.business_id is None or self.product_id is not None or self.category_id is not None:
                raise ValueError("seller scope requires business_id only")
        elif self.scope == "platform":
            if self.business_id is not None or self.category_id is not None or self.product_id is not None:
                raise ValueError("platform scope must not set business_id, category_id, or product_id")
        return self


class SellerReturnPolicyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    return_window_days: int = Field(ge=0, le=3650)
    is_active: bool = True
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @model_validator(mode="after")
    def _validate_dates(self):
        ef = _ensure_utc(self.effective_from)
        eu = _ensure_utc(self.effective_until)
        if ef is not None and eu is not None and eu <= ef:
            raise ValueError("effective_until must be after effective_from")
        return self


class ReturnPolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    return_window_days: int | None = Field(default=None, ge=0, le=3650)
    is_active: bool | None = None
    effective_from: datetime | None = None
    effective_until: datetime | None = None


class ReturnPolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    scope: str
    business_id: UUID | None
    category_id: UUID | None
    product_id: UUID | None
    return_window_days: int
    is_active: bool
    effective_from: datetime | None
    effective_until: datetime | None
    created_by_user_id: UUID | None
    updated_by_user_id: UUID | None
    created_at: datetime
    updated_at: datetime


class ReturnPolicyListResponse(PaginatedResponse[ReturnPolicyResponse]):
    pass


class PublicReturnPolicyResponse(BaseModel):
    product_id: UUID
    source: str
    scope: str | None = None
    return_window_days: int | None = None
    returnable: bool

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, field_validator

from app.schemas.pagination import PaginatedResponse


def _ensure_utc_datetime(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


UtcDateTime = Annotated[datetime, BeforeValidator(_ensure_utc_datetime)]


def _parse_commission_rate(value: Any) -> Decimal:
    """Strictly parse commission rate as Decimal (never float/bool) in [0, 1] with <= 4 dp."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("rate must be a decimal value or decimal string, never float")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("rate cannot be blank")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError("rate must be a valid decimal") from exc
    else:
        raise ValueError("rate must be a valid decimal")

    if not dec.is_finite():
        raise ValueError("rate must be finite")
    if dec < Decimal("0") or dec > Decimal("1"):
        raise ValueError("rate must be between 0 and 1")
    exponent = dec.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -4:
        raise ValueError("rate cannot have more than 4 decimal places")
    return dec.quantize(Decimal("0.0001"))


class CommissionRuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    business_id: UUID | None = None
    rate: Decimal
    is_active: bool = True

    @field_validator("rate", mode="before")
    @classmethod
    def validate_rate(cls, v: Any) -> Decimal:
        return _parse_commission_rate(v)


class CommissionRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rate: Decimal | None = None
    is_active: bool | None = None

    @field_validator("rate", mode="before")
    @classmethod
    def validate_rate(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        return _parse_commission_rate(v)


class CommissionRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID | None = None
    business_name: str | None = None
    business_slug: str | None = None
    scope: str
    rate: Decimal
    is_active: bool
    created_by_user_id: UUID | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class CommissionRuleListResponse(PaginatedResponse[CommissionRuleResponse]):
    pass

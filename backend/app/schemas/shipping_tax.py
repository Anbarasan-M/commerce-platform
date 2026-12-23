from datetime import datetime, timezone
from decimal import Decimal
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.pagination import PaginatedResponse

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_TAX_CLASS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")


def _normalize_country(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if not _COUNTRY_RE.fullmatch(cleaned):
        raise ValueError("country_code must be a 2-letter uppercase ISO country code")
    return cleaned


def _normalize_currency(value: str) -> str:
    cleaned = value.strip().upper()
    if not _CURRENCY_RE.fullmatch(cleaned):
        raise ValueError("currency must be a 3-letter uppercase ISO currency code")
    return cleaned


def _normalize_optional_currency(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if not _CURRENCY_RE.fullmatch(cleaned):
        raise ValueError("currency must be a 3-letter uppercase ISO currency code")
    return cleaned


def _normalize_region(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(value.strip().split())
    return cleaned if cleaned else None


def _normalize_tax_class(value: str) -> str:
    cleaned = value.strip().lower()
    if not _TAX_CLASS_RE.fullmatch(cleaned):
        raise ValueError(
            "tax_class must start with alphanumeric and contain only lowercase letters, digits, '_' or '-'"
        )
    return cleaned


def _reject_float(value):
    if isinstance(value, (float, bool)):
        raise ValueError("Monetary and rate values must be Decimal strings or integers, never float")
    return value


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ShippingRuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    business_id: UUID | None = None
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=100)
    currency: str = Field(min_length=3, max_length=3)
    flat_rate: Decimal = Field(ge=Decimal("0.00"), max_digits=12, decimal_places=2)
    free_shipping_threshold: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), max_digits=12, decimal_places=2
    )
    priority: int = Field(default=0, ge=-1000, le=10000)
    is_active: bool = True
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @field_validator("flat_rate", "free_shipping_threshold", mode="before")
    @classmethod
    def _no_float(cls, value):
        return _reject_float(value)

    @field_validator("country_code")
    @classmethod
    def _clean_country(cls, value: str | None) -> str | None:
        return _normalize_country(value)

    @field_validator("currency")
    @classmethod
    def _clean_currency(cls, value: str) -> str:
        return _normalize_currency(value)

    @field_validator("region")
    @classmethod
    def _clean_region(cls, value: str | None) -> str | None:
        return _normalize_region(value)

    @model_validator(mode="after")
    def _validate_consistency(self):
        if self.country_code is None and self.region is not None:
            raise ValueError("region cannot be set when country_code is wildcard (null)")
        ef = _ensure_utc(self.effective_from)
        eu = _ensure_utc(self.effective_until)
        if ef is not None and eu is not None and eu <= ef:
            raise ValueError("effective_until must be after effective_from")
        return self


class ShippingRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=100)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    flat_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), max_digits=12, decimal_places=2)
    free_shipping_threshold: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), max_digits=12, decimal_places=2
    )
    priority: int | None = Field(default=None, ge=-1000, le=10000)
    is_active: bool | None = None
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @field_validator("flat_rate", "free_shipping_threshold", mode="before")
    @classmethod
    def _no_float(cls, value):
        return _reject_float(value)

    @field_validator("country_code")
    @classmethod
    def _clean_country(cls, value: str | None) -> str | None:
        return _normalize_country(value)

    @field_validator("currency")
    @classmethod
    def _clean_currency(cls, value: str | None) -> str | None:
        return _normalize_optional_currency(value)

    @field_validator("region")
    @classmethod
    def _clean_region(cls, value: str | None) -> str | None:
        return _normalize_region(value)


class ShippingRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID | None
    country_code: str | None
    region: str | None
    currency: str
    flat_rate: Decimal
    free_shipping_threshold: Decimal | None
    priority: int
    is_active: bool
    effective_from: datetime | None
    effective_until: datetime | None
    created_at: datetime
    updated_at: datetime


class ShippingRuleListResponse(PaginatedResponse[ShippingRuleResponse]):
    pass


class TaxRuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=100)
    tax_class: str = Field(default="standard", min_length=1, max_length=50)
    tax_name: str = Field(min_length=1, max_length=50)
    rate: Decimal = Field(ge=Decimal("0.0000"), le=Decimal("1.0000"), max_digits=6, decimal_places=4)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    priority: int = Field(default=0, ge=-1000, le=10000)
    is_active: bool = True
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @field_validator("rate", mode="before")
    @classmethod
    def _no_float(cls, value):
        return _reject_float(value)

    @field_validator("country_code")
    @classmethod
    def _clean_country(cls, value: str | None) -> str | None:
        return _normalize_country(value)

    @field_validator("region")
    @classmethod
    def _clean_region(cls, value: str | None) -> str | None:
        return _normalize_region(value)

    @field_validator("tax_class")
    @classmethod
    def _clean_tax_class(cls, value: str) -> str:
        return _normalize_tax_class(value)

    @field_validator("tax_name")
    @classmethod
    def _clean_tax_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("tax_name cannot be blank")
        return cleaned

    @field_validator("currency")
    @classmethod
    def _clean_currency(cls, value: str | None) -> str | None:
        return _normalize_optional_currency(value)

    @model_validator(mode="after")
    def _validate_consistency(self):
        if self.country_code is None and self.region is not None:
            raise ValueError("region cannot be set when country_code is wildcard (null)")
        ef = _ensure_utc(self.effective_from)
        eu = _ensure_utc(self.effective_until)
        if ef is not None and eu is not None and eu <= ef:
            raise ValueError("effective_until must be after effective_from")
        return self


class TaxRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=100)
    tax_class: str | None = Field(default=None, min_length=1, max_length=50)
    tax_name: str | None = Field(default=None, min_length=1, max_length=50)
    rate: Decimal | None = Field(default=None, ge=Decimal("0.0000"), le=Decimal("1.0000"), max_digits=6, decimal_places=4)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    priority: int | None = Field(default=None, ge=-1000, le=10000)
    is_active: bool | None = None
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    @field_validator("rate", mode="before")
    @classmethod
    def _no_float(cls, value):
        return _reject_float(value)

    @field_validator("country_code")
    @classmethod
    def _clean_country(cls, value: str | None) -> str | None:
        return _normalize_country(value)

    @field_validator("region")
    @classmethod
    def _clean_region(cls, value: str | None) -> str | None:
        return _normalize_region(value)

    @field_validator("tax_class")
    @classmethod
    def _clean_tax_class(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_tax_class(value)

    @field_validator("tax_name")
    @classmethod
    def _clean_tax_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("tax_name cannot be blank")
        return cleaned

    @field_validator("currency")
    @classmethod
    def _clean_currency(cls, value: str | None) -> str | None:
        return _normalize_optional_currency(value)


class TaxRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    country_code: str | None
    region: str | None
    tax_class: str
    tax_name: str
    rate: Decimal
    currency: str | None
    priority: int
    is_active: bool
    effective_from: datetime | None
    effective_until: datetime | None
    created_at: datetime
    updated_at: datetime


class TaxRuleListResponse(PaginatedResponse[TaxRuleResponse]):
    pass

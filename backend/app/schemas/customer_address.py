from datetime import datetime
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_COUNTRY_CODE_RE = re.compile(r"^[A-Z]{2}$")
_INDIA_PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
_POSTAL_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\s-]{1,19}$")


def _strip_required(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} cannot be blank")
    return cleaned


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


class CustomerAddressCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(min_length=2, max_length=150)
    phone_number: str = Field(min_length=7, max_length=30)
    address_line_1: str = Field(min_length=3, max_length=200)
    address_line_2: str | None = Field(default=None, max_length=200)
    landmark: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=2, max_length=100)
    state_province: str = Field(min_length=2, max_length=100)
    postal_code: str = Field(min_length=3, max_length=20)
    country_code: str = Field(min_length=2, max_length=2)
    address_label: str | None = Field(default=None, max_length=50)
    is_default_shipping: bool = False
    is_default_billing: bool = False

    @field_validator("full_name", "phone_number", "address_line_1", "city", "state_province")
    @classmethod
    def _clean_required(cls, value: str) -> str:
        return _strip_required(value, "Field")

    @field_validator("address_line_2", "landmark", "address_label")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @field_validator("country_code")
    @classmethod
    def _normalize_country_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _COUNTRY_CODE_RE.fullmatch(cleaned):
            raise ValueError("country_code must be a 2-letter uppercase ISO country code")
        return cleaned

    @field_validator("postal_code")
    @classmethod
    def _clean_postal_code(cls, value: str) -> str:
        cleaned = value.strip()
        if not _POSTAL_CODE_RE.fullmatch(cleaned):
            raise ValueError("postal_code contains invalid characters")
        return cleaned

    @model_validator(mode="after")
    def _validate_india_pin(self):
        if self.country_code == "IN" and not _INDIA_PIN_RE.fullmatch(self.postal_code):
            raise ValueError("Indian postal code must be a valid 6-digit PIN code")
        return self


class CustomerAddressUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: str | None = Field(default=None, min_length=2, max_length=150)
    phone_number: str | None = Field(default=None, min_length=7, max_length=30)
    address_line_1: str | None = Field(default=None, min_length=3, max_length=200)
    address_line_2: str | None = Field(default=None, max_length=200)
    landmark: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, min_length=2, max_length=100)
    state_province: str | None = Field(default=None, min_length=2, max_length=100)
    postal_code: str | None = Field(default=None, min_length=3, max_length=20)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    address_label: str | None = Field(default=None, max_length=50)
    is_default_shipping: bool | None = None
    is_default_billing: bool | None = None

    @field_validator("full_name", "phone_number", "address_line_1", "city", "state_province")
    @classmethod
    def _clean_required_if_present(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_required(value, "Field")

    @field_validator("address_line_2", "landmark", "address_label")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @field_validator("country_code")
    @classmethod
    def _normalize_country_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not _COUNTRY_CODE_RE.fullmatch(cleaned):
            raise ValueError("country_code must be a 2-letter uppercase ISO country code")
        return cleaned

    @field_validator("postal_code")
    @classmethod
    def _clean_postal_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _POSTAL_CODE_RE.fullmatch(cleaned):
            raise ValueError("postal_code contains invalid characters")
        return cleaned


class CustomerAddressResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    customer_id: UUID
    full_name: str
    phone_number: str
    address_line_1: str
    address_line_2: str | None
    landmark: str | None
    city: str
    state_province: str
    postal_code: str
    country_code: str
    address_label: str | None
    is_default_shipping: bool
    is_default_billing: bool
    created_at: datetime
    updated_at: datetime

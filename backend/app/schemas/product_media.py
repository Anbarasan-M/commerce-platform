from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

_CONTROL_OR_WHITESPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_ALLOWED_IMAGE_SCHEMES = frozenset({"http", "https"})


def _ensure_utc_datetime(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


UtcDateTime = Annotated[datetime, BeforeValidator(_ensure_utc_datetime)]


def validate_safe_image_url(value: Any) -> str:
    """
    Validate URL-based product media references without performing any remote HTTP fetch.
    Permits only explicit http/https URLs with a valid hostname and no embedded credentials.
    """
    if not isinstance(value, str):
        raise ValueError("image_url must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("image_url cannot be blank")
    if len(cleaned) > 1000:
        raise ValueError("image_url cannot exceed 1000 characters")
    if _CONTROL_OR_WHITESPACE_RE.search(cleaned) or "\\" in cleaned:
        raise ValueError("image_url contains invalid characters")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_IMAGE_SCHEMES:
        raise ValueError("image_url must use http or https scheme")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("image_url must include a valid host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("image_url must not contain embedded credentials")

    return cleaned


class ProductMediaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_url: str = Field(..., min_length=1, max_length=1000)
    alt_text: str | None = Field(default=None, max_length=255)
    position: int = Field(default=0, ge=0)
    is_primary: bool = False
    variant_id: UUID | None = None

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, v: str) -> str:
        return validate_safe_image_url(v)

    @field_validator("alt_text")
    @classmethod
    def validate_alt_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ProductMediaUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_url: str | None = Field(default=None, min_length=1, max_length=1000)
    alt_text: str | None = Field(default=None, max_length=255)
    position: int | None = Field(default=None, ge=0)
    is_primary: bool | None = None
    variant_id: UUID | None = None

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_image_url(v)

    @field_validator("alt_text")
    @classmethod
    def validate_alt_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ProductMediaReorderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ordered_ids: list[UUID] = Field(..., min_length=1)

    @field_validator("ordered_ids")
    @classmethod
    def validate_unique_ids(cls, v: list[UUID]) -> list[UUID]:
        if len(set(v)) != len(v):
            raise ValueError("Duplicate media IDs are not allowed in ordered_ids")
        return v


class ProductMediaResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    product_id: UUID
    variant_id: UUID | None = None
    image_url: str
    alt_text: str | None = None
    position: int
    is_primary: bool
    created_at: UtcDateTime

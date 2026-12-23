import re
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.schemas.pagination import PaginatedResponse

_TAX_CLASS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")


def _normalize_tax_class(value: str) -> str:
    cleaned = value.strip().lower()
    if not _TAX_CLASS_RE.fullmatch(cleaned):
        raise ValueError(
            "tax_class must start with alphanumeric and contain only lowercase letters, digits, '_' or '-'"
        )
    return cleaned


class ProductCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(min_length=2, max_length=220)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=100)
    tax_class: str = Field(default="standard", min_length=1, max_length=50)
    category_ids: list[UUID] = Field(default_factory=list)

    @field_validator("tax_class")
    @classmethod
    def _clean_tax_class(cls, value: str) -> str:
        return _normalize_tax_class(value)


class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=220)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=100)
    tax_class: str | None = Field(default=None, min_length=1, max_length=50)
    category_ids: list[UUID] | None = None

    @field_validator("tax_class")
    @classmethod
    def _clean_tax_class(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_tax_class(value)


class ProductResponse(BaseModel):
    id: UUID
    business_id: UUID
    store_id: UUID
    name: str
    slug: str
    description: str | None
    brand: str | None
    tax_class: str = "standard"
    status: str
    categories: list["CategoryResponse"] = []

    model_config = {"from_attributes": True}


class CategoryResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    description: str | None
    parent_id: UUID | None
    status: str

    model_config = {"from_attributes": True}


class ProductListResponse(PaginatedResponse[ProductResponse]):
    pass

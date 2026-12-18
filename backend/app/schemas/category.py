from uuid import UUID
from pydantic import BaseModel, Field


class CategoryCreate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    slug: str = Field(min_length=2, max_length=170)
    description: str | None = None
    parent_id: UUID | None = None


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=150)
    slug: str | None = Field(default=None, min_length=2, max_length=170)
    description: str | None = None
    parent_id: UUID | None = None


class CategoryResponse(BaseModel):
    id: UUID
    business_id: UUID | None
    parent_id: UUID | None
    name: str
    slug: str
    description: str | None
    status: str
    children: list["CategoryResponse"] = []

    model_config = {"from_attributes": True}
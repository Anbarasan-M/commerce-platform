from uuid import UUID
from pydantic import BaseModel, Field


class ProductCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(min_length=2, max_length=220)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=100)
    category_ids: list[UUID] = Field(default_factory=list)


class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=220)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=100)
    category_ids: list[UUID] | None = None


class ProductResponse(BaseModel):
    id: UUID
    business_id: UUID
    store_id: UUID
    name: str
    slug: str
    description: str | None
    brand: str | None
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
    
class ProductListResponse(BaseModel):
    items: list[ProductResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
    

class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=220)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=100)
    category_ids: list[UUID] | None = None
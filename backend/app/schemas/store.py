from uuid import UUID
from pydantic import BaseModel, Field


class StoreCreate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    slug: str = Field(min_length=2, max_length=150)
    description: str | None = None
    logo_url: str | None = None
    banner_url: str | None = None


class StoreResponse(BaseModel):
    id: UUID
    business_id: UUID
    name: str
    slug: str
    description: str | None
    logo_url: str | None
    banner_url: str | None
    status: str
    
class StoreUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=150)
    slug: str | None = Field(default=None, min_length=2, max_length=150)
    description: str | None = None
    logo_url: str | None = None
    banner_url: str | None = None
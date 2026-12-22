from uuid import UUID
from pydantic import BaseModel, Field


class StoreCreate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    slug: str = Field(min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    logo_url: str | None = Field(default=None, max_length=500)
    banner_url: str | None = Field(default=None, max_length=500)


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
    description: str | None = Field(default=None, max_length=2000)
    logo_url: str | None = Field(default=None, max_length=500)
    banner_url: str | None = Field(default=None, max_length=500)


class SellerStaffMemberResponse(BaseModel):
    """Safe read-only projection of a seller business member (no credentials or internal secrets)."""

    membership_id: UUID
    user_id: UUID
    first_name: str
    last_name: str | None = None
    email: str
    role: str
    status: str
from datetime import datetime
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
)


class CustomerCreate(BaseModel):

    first_name: str = Field(
        min_length=1,
        max_length=100
    )

    last_name: str = Field(
        min_length=1,
        max_length=100
    )

    email: EmailStr | None = None

    phone: str | None = Field(
        default=None,
        max_length=30
    )


class CustomerUpdate(BaseModel):

    first_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100
    )

    last_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100
    )

    email: EmailStr | None = None

    phone: str | None = Field(
        default=None,
        max_length=30
    )

    status: str | None = None


class CustomerResponse(BaseModel):

    id: UUID
    business_id: UUID | None = None
    user_id: UUID | None = None

    first_name: str
    last_name: str

    email: str | None
    phone: str | None

    status: str

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MarketplaceCustomerUpdate(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=30)
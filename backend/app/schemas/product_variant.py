from uuid import UUID
from decimal import Decimal

from pydantic import (
    BaseModel,
    Field,
    ConfigDict,
    model_validator
)


class ProductVariantCreate(BaseModel):

    name: str = Field(min_length=1, max_length=150)

    sku: str = Field(min_length=1, max_length=100)

    price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)

    compare_at_price: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2
    )

    attributes: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_prices(self):

        if (
            self.compare_at_price is not None
            and self.compare_at_price < self.price
        ):
            raise ValueError(
                "Compare-at price must be greater than or equal to selling price"
            )

        return self


class ProductVariantUpdate(BaseModel):

    name: str | None = Field(default=None, min_length=1, max_length=150)

    sku: str | None = Field(default=None, min_length=1, max_length=100)

    price: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2
    )

    compare_at_price: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2
    )

    attributes: dict[str, str] | None = None


class ProductVariantResponse(BaseModel):

    id: UUID
    product_id: UUID

    name: str
    sku: str

    price: Decimal
    compare_at_price: Decimal | None

    attributes: dict[str, str]
    status: str

    model_config = ConfigDict(from_attributes=True)
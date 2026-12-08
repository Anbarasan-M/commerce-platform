from uuid import UUID

from sqlalchemy.orm import Session

from sqlalchemy.exc import IntegrityError

from app.models.product import Product
from app.models.product_variant import ProductVariant

from app.schemas.product_variant import (
    ProductVariantCreate,
    ProductVariantUpdate
)


def create_product_variant(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_data: ProductVariantCreate
):

    # Verify that the product belongs to this business and store
    product = (
        db.query(Product)
        .filter(
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.status != "inactive"
        )
        .first()
    )

    if product is None:
        raise ValueError("Product not found")

    sku = variant_data.sku.strip().upper()

    if not sku:
        raise ValueError("SKU cannot be empty")

    existing_variant = (
        db.query(ProductVariant)
        .filter(
            ProductVariant.product_id == product_id,
            ProductVariant.sku == sku
        )
        .first()
    )

    if existing_variant:
        raise ValueError("Variant SKU already exists")

    variant = ProductVariant(
        product_id=product_id,
        name=variant_data.name.strip(),
        sku=sku,
        price=variant_data.price,
        compare_at_price=variant_data.compare_at_price,
        attributes=variant_data.attributes
    )

    try:
        db.add(variant)
        db.commit()
        db.refresh(variant)

    except IntegrityError:
        db.rollback()
        raise ValueError("Variant SKU already exists")

    except Exception:
        db.rollback()
        raise

    return variant


def get_product_variants(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID
):

    product = (
        db.query(Product)
        .filter(
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.status != "inactive"
        )
        .first()
    )

    if product is None:
        raise ValueError("Product not found")

    return (
        db.query(ProductVariant)
        .filter(
            ProductVariant.product_id == product_id,
            ProductVariant.status == "active"
        )
        .order_by(ProductVariant.name)
        .all()
    )


def get_product_variant_by_id(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID
):

    variant = (
        db.query(ProductVariant)
        .join(Product)
        .filter(
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.status != "inactive",
            ProductVariant.id == variant_id,
            ProductVariant.status == "active"
        )
        .first()
    )

    if variant is None:
        raise ValueError("Product variant not found")

    return variant


def update_product_variant(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,
    variant_data: ProductVariantUpdate
):

    variant = get_product_variant_by_id(
        db=db,
        business_id=business_id,
        store_id=store_id,
        product_id=product_id,
        variant_id=variant_id
    )

    update_data = variant_data.model_dump(exclude_unset=True)

    if "name" in update_data:

        if update_data["name"] is None:
            raise ValueError("Variant name cannot be null")

        name = update_data["name"].strip()

        if not name:
            raise ValueError("Variant name cannot be empty")

        variant.name = name

    if "sku" in update_data:

        if update_data["sku"] is None:
            raise ValueError("SKU cannot be null")

        sku = update_data["sku"].strip().upper()

        if not sku:
            raise ValueError("SKU cannot be empty")

        existing_variant = (
            db.query(ProductVariant)
            .filter(
                ProductVariant.product_id == product_id,
                ProductVariant.sku == sku,
                ProductVariant.id != variant_id
            )
            .first()
        )

        if existing_variant:
            raise ValueError("Variant SKU already exists")

        variant.sku = sku

    if "price" in update_data:

        if update_data["price"] is None:
            raise ValueError("Price cannot be null")

        variant.price = update_data["price"]

    if "compare_at_price" in update_data:
        variant.compare_at_price = update_data["compare_at_price"]

    if "attributes" in update_data:

        if update_data["attributes"] is None:
            raise ValueError("Attributes cannot be null")

        variant.attributes = update_data["attributes"]

    if (
        variant.compare_at_price is not None
        and variant.compare_at_price < variant.price
    ):
        raise ValueError(
            "Compare-at price must be greater than or equal to selling price"
        )

    try:
        db.commit()
        db.refresh(variant)

    except IntegrityError:
        db.rollback()
        raise ValueError("Variant SKU already exists")

    except Exception:
        db.rollback()
        raise

    return variant


def delete_product_variant(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID
):

    variant = get_product_variant_by_id(
        db=db,
        business_id=business_id,
        store_id=store_id,
        product_id=product_id,
        variant_id=variant_id
    )

    try:
        variant.status = "inactive"

        db.commit()

    except Exception:
        db.rollback()
        raise
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.exc import IntegrityError

from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.category import Category
from app.models.store import Store
from app.models.business import Business
from app.schemas.product import ProductCreate, ProductUpdate
from app.services.pagination import apply_sorting, build_paginated_response
from uuid import UUID


class ProductNotFoundError(ValueError):
    """Raised when a product does not exist within the seller's store."""


class ProductStateConflictError(ValueError):
    """Raised when a product lifecycle transition is not allowed."""


PRODUCT_SORT_COLUMNS = {
    "name": Product.name,
    "status": Product.status,
    "brand": Product.brand,
}


def create_product(
    db: Session,
    product_data: ProductCreate,
    business_id,
    store_id
) -> Product:

    # Validate store ownership and status
    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active"
        )
        .first()
    )

    if store is None:
        raise ValueError("Store not found or inactive")

    # Normalize product details
    name = product_data.name.strip()
    slug = product_data.slug.strip().lower()

    if not name:
        raise ValueError("Product name cannot be empty")

    if not slug:
        raise ValueError("Product slug cannot be empty")

    # Check product slug uniqueness within the store
    existing_product = (
        db.query(Product)
        .filter(
            Product.store_id == store_id,
            Product.slug == slug
        )
        .first()
    )

    if existing_product:
        raise ValueError("A product with this slug already exists")

    # Validate category ownership
    categories = []

    if product_data.category_ids:
        category_ids = set(product_data.category_ids)

        categories = (
            db.query(Category)
            .filter(
                Category.id.in_(category_ids),
                (Category.business_id == business_id)
                | (Category.business_id.is_(None)),
                Category.status == "active"
            )
            .all()
        )

        if len(categories) != len(category_ids):
            raise ValueError("One or more categories are invalid")

    # Create product
    product = Product(
        business_id=business_id,
        store_id=store_id,
        name=name,
        slug=slug,
        description=product_data.description,
        brand=product_data.brand,
        tax_class=product_data.tax_class,
        status="draft",
        categories=categories
    )

    try:
        db.add(product)
        db.commit()
        db.refresh(product)

    except IntegrityError:
        db.rollback()
        raise ValueError(
            "Product could not be created. Check the product slug."
        )

    except Exception:
        db.rollback()
        raise

    return product

def get_business_products(
    db: Session,
    business_id,
    store_id,
    page: int = 1,
    page_size: int = 10,
    category_id=None,
    search: str | None = None,
    status: str | None = None,
    sort_by: str = "name",
    sort_order: str = "asc",
):
    # Validate store ownership and status
    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active"
        )
        .first()
    )

    if store is None:
        raise ValueError("Store not found or inactive")

    # Base query: only products belonging to this store and business
    query = db.query(Product).filter(
        Product.business_id == business_id,
        Product.store_id == store_id,
        Product.status != "inactive"
    )

    # Filter by category
    if category_id:
        category = (
            db.query(Category)
            .filter(
                Category.id == category_id,
                (Category.business_id == business_id)
                | (Category.business_id.is_(None)),
                Category.status == "active"
            )
            .first()
        )

        if category is None:
            raise ValueError("Invalid category")

        query = query.filter(
            Product.categories.any(Category.id == category_id)
        )

    # Filter by status (still excludes inactive unless explicitly queried? keep inactive hidden by default)
    if status:
        query = query.filter(Product.status == status)

    # Search by product name
    if search:
        escaped = (
            search.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        query = query.filter(
            Product.name.ilike(f"%{escaped}%", escape="\\")
        )

    # Calculate total matching products
    total = query.count()

    sorted_query = apply_sorting(
        query, Product, PRODUCT_SORT_COLUMNS, sort_by, sort_order
    )

    products = (
        sorted_query
        .options(selectinload(Product.categories))
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return build_paginated_response(products, total, page, page_size)

def get_product_by_id(
    db: Session,
    business_id,
    store_id,
    product_id
) -> Product:

    product = (
        db.query(Product)
        .options(selectinload(Product.categories))
        .filter(
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.id == product_id
        )
        .first()
    )

    if product is None:
        raise ValueError("Product not found")

    return product

def update_product(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    product_data: ProductUpdate
) -> Product:

    # 1. Find the product within the requested business and store
    product = (
        db.query(Product)
        .options(selectinload(Product.categories))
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

    # 2. Get only fields supplied by the client
    update_data = product_data.model_dump(exclude_unset=True)

    # 3. Handle category IDs separately
    category_ids = update_data.pop("category_ids", None)

    # 4. Update name
    if "name" in update_data:
        if update_data["name"] is None:
            raise ValueError("Product name cannot be null")

        name = update_data["name"].strip()

        if not name:
            raise ValueError("Product name cannot be empty")

        product.name = name

    # 5. Update slug
    if "slug" in update_data:
        if update_data["slug"] is None:
            raise ValueError("Product slug cannot be null")

        slug = update_data["slug"].strip().lower()

        if not slug:
            raise ValueError("Product slug cannot be empty")

        existing_product = (
            db.query(Product)
            .filter(
                Product.business_id == business_id,
                Product.store_id == store_id,
                Product.slug == slug,
                Product.id != product_id
            )
            .first()
        )

        if existing_product:
            raise ValueError("Product slug already exists")

        product.slug = slug

    # 6. Update description and brand
    if "description" in update_data:
        product.description = update_data["description"]

    if "brand" in update_data:
        product.brand = update_data["brand"]

    if "tax_class" in update_data:
        if update_data["tax_class"] is None:
            raise ValueError("tax_class cannot be null")
        product.tax_class = update_data["tax_class"]

    # 7. Update category associations if category_ids was supplied
    if category_ids is not None:

        unique_category_ids = set(category_ids)

        if unique_category_ids:
            categories = (
                db.query(Category)
                .filter(
                    Category.id.in_(unique_category_ids),
                    (Category.business_id == business_id)
                | (Category.business_id.is_(None)),
                    Category.status == "active"
                )
                .all()
            )

            if len(categories) != len(unique_category_ids):
                raise ValueError(
                    "One or more categories are invalid or inactive"
                )

            product.categories = categories

        else:
            product.categories = []

    # 8. Save changes
    try:
        db.commit()
        db.refresh(product)

    except IntegrityError:
        db.rollback()
        raise ValueError("Product slug already exists")

    except Exception:
        db.rollback()
        raise

    return product


def delete_product(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID
) -> None:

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

    try:
        product.status = "inactive"

        db.commit()

    except Exception:
        db.rollback()
        raise


def publish_product(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
) -> Product:
    """Publish a draft product after validating seller approval and active sellable variants."""
    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )
    if business is None:
        raise ProductNotFoundError("Business not found")
    if business.status != "active":
        raise PermissionError("Business must be active to publish products")
    if business.approval_status != "approved":
        raise PermissionError("Seller business must be approved to publish products")

    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active",
        )
        .first()
    )
    if store is None:
        raise ProductNotFoundError("Store not found or inactive")

    product = db.execute(
        select(Product)
        .options(selectinload(Product.categories))
        .where(
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if product is None:
        raise ProductNotFoundError("Product not found")
    if product.status == "inactive":
        raise ProductStateConflictError("Inactive or deleted products cannot be published")

    name = (product.name or "").strip()
    slug = (product.slug or "").strip()
    if len(name) < 2:
        raise ValueError("Product name must be at least 2 characters before publishing")
    if len(slug) < 2:
        raise ValueError("Product slug must be at least 2 characters before publishing")

    has_sellable_variant = (
        db.query(ProductVariant.id)
        .filter(
            ProductVariant.product_id == product.id,
            ProductVariant.status == "active",
            ProductVariant.price > Decimal("0"),
        )
        .first()
        is not None
    )
    if not has_sellable_variant:
        raise ValueError(
            "Product must have at least one active variant with a positive price before publishing"
        )

    if product.status == "active":
        return product

    if product.status != "draft":
        raise ProductStateConflictError(
            f"Product in status '{product.status}' cannot be published"
        )

    try:
        product.status = "active"
        db.commit()
        db.refresh(product)
    except Exception:
        db.rollback()
        raise

    return product


def unpublish_product(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
) -> Product:
    """Unpublish an active product back to draft without deleting it or its media."""
    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )
    if business is None:
        raise ProductNotFoundError("Business not found")
    if business.status != "active":
        raise PermissionError("Business must be active to unpublish products")

    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active",
        )
        .first()
    )
    if store is None:
        raise ProductNotFoundError("Store not found or inactive")

    product = db.execute(
        select(Product)
        .options(selectinload(Product.categories))
        .where(
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if product is None:
        raise ProductNotFoundError("Product not found")
    if product.status == "inactive":
        raise ProductStateConflictError("Inactive or deleted products cannot be unpublished")

    if product.status == "draft":
        return product

    if product.status != "active":
        raise ProductStateConflictError(
            f"Product in status '{product.status}' cannot be unpublished"
        )

    try:
        product.status = "draft"
        db.commit()
        db.refresh(product)
    except Exception:
        db.rollback()
        raise

    return product
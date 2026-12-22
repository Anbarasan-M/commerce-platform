from decimal import Decimal
from math import ceil
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.models.business import Business
from app.models.category import Category
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.product_media import ProductMedia
from app.models.product_variant import ProductVariant
from app.models.store import Store


def _approved_marketplace_products_query(db: Session):
    """Base query for discoverable products from active, approved sellers."""
    return (
        db.query(Product, Store, Business)
        .join(Store, Store.id == Product.store_id)
        .join(Business, Business.id == Product.business_id)
        .options(selectinload(Product.categories))
        .filter(
            Business.status == "active",
            Business.approval_status == "approved",
            Store.status == "active",
            Product.status == "active",
        )
    )


def _load_media_by_product(
    db: Session,
    product_ids: list[UUID],
) -> tuple[dict[UUID, list[dict]], dict[UUID, list[dict]]]:
    """Batch-load product-level and variant-level media in deterministic order without N+1."""
    if not product_ids:
        return {}, {}

    rows = (
        db.query(ProductMedia)
        .filter(ProductMedia.product_id.in_(product_ids))
        .order_by(
            ProductMedia.position.asc(),
            ProductMedia.created_at.asc(),
            ProductMedia.id.asc(),
        )
        .all()
    )
    product_media_map: dict[UUID, list[dict]] = {}
    variant_media_map: dict[UUID, list[dict]] = {}
    for row in rows:
        serialized = {
            "id": row.id,
            "variant_id": row.variant_id,
            "image_url": row.image_url,
            "alt_text": row.alt_text,
            "position": row.position,
            "is_primary": row.is_primary,
        }
        if row.variant_id is None:
            product_media_map.setdefault(row.product_id, []).append(serialized)
        else:
            variant_media_map.setdefault(row.variant_id, []).append(serialized)
    return product_media_map, variant_media_map


def _load_variants_with_stock(
    db: Session,
    product_ids: list[UUID],
    variant_media_map: dict[UUID, list[dict]] | None = None,
) -> dict[UUID, list[dict]]:
    if not product_ids:
        return {}

    rows = (
        db.query(ProductVariant, Inventory)
        .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
        .filter(
            ProductVariant.product_id.in_(product_ids),
            ProductVariant.status == "active",
        )
        .order_by(ProductVariant.price.asc(), ProductVariant.id.asc())
        .all()
    )

    variants_by_product: dict[UUID, list[dict]] = {}
    for variant, inventory in rows:
        available = (
            max(0, inventory.quantity_on_hand - inventory.reserved_quantity)
            if inventory is not None
            else 0
        )
        variants_by_product.setdefault(variant.product_id, []).append(
            {
                "id": variant.id,
                "name": variant.name,
                "sku": variant.sku,
                "price": variant.price,
                "compare_at_price": variant.compare_at_price,
                "attributes": variant.attributes,
                "available_quantity": available,
                "media": (
                    variant_media_map.get(variant.id, [])
                    if variant_media_map is not None
                    else []
                ),
            }
        )
    return variants_by_product


def _serialize_marketplace_product(
    product: Product,
    store: Store,
    business: Business,
    variants: list[dict],
    product_media: list[dict] | None = None,
) -> dict:
    media_list = product_media or []
    primary_url = next(
        (m["image_url"] for m in media_list if m["is_primary"]),
        None,
    )
    if primary_url is None and media_list:
        primary_url = media_list[0]["image_url"]
    if primary_url is None:
        for variant in variants:
            v_media = variant.get("media") or []
            v_primary = next(
                (m["image_url"] for m in v_media if m["is_primary"]),
                None,
            )
            if v_primary:
                primary_url = v_primary
                break
            if v_media:
                primary_url = v_media[0]["image_url"]
                break

    return {
        "id": product.id,
        "business_id": business.id,
        "store_id": store.id,
        "store_name": store.name,
        "store_slug": store.slug,
        "currency": business.currency,
        "name": product.name,
        "slug": product.slug,
        "description": product.description,
        "brand": product.brand,
        "primary_image_url": primary_url,
        "media": media_list,
        "categories": [
            {
                "id": cat.id,
                "name": cat.name,
                "slug": cat.slug,
                "parent_id": cat.parent_id,
            }
            for cat in product.categories
            if cat.status == "active"
        ],
        "variants": variants,
    }


def list_marketplace_products(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    category_id: UUID | None = None,
    business_id: UUID | None = None,
    store_slug: str | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    sort_by: str = "name",
    sort_order: str = "asc",
) -> dict:
    """List active products across all approved marketplace sellers."""
    query = _approved_marketplace_products_query(db)

    if search:
        escaped = (
            search.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        term = f"%{escaped}%"
        query = query.filter(
            Product.name.ilike(term, escape="\\")
            | Product.description.ilike(term, escape="\\")
            | Product.brand.ilike(term, escape="\\")
        )

    if category_id is not None:
        query = query.filter(Product.categories.any(Category.id == category_id))

    if business_id is not None:
        query = query.filter(Product.business_id == business_id)

    if store_slug:
        query = query.filter(Store.slug == store_slug.strip().lower())

    if min_price is not None or max_price is not None:
        variant_sub = db.query(ProductVariant.product_id).filter(
            ProductVariant.status == "active"
        )
        if min_price is not None:
            variant_sub = variant_sub.filter(ProductVariant.price >= min_price)
        if max_price is not None:
            variant_sub = variant_sub.filter(ProductVariant.price <= max_price)
        query = query.filter(Product.id.in_(variant_sub))

    sort_col = {
        "name": Product.name,
        "brand": Product.brand,
    }.get(sort_by)
    if sort_col is None:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    if sort_order not in {"asc", "desc"}:
        raise ValueError(f"Unsupported sort_order: {sort_order}")

    total = query.count()
    total_pages = ceil(total / page_size) if total else 0
    skip = (page - 1) * page_size

    if total == 0 or skip >= total:
        return {
            "items": [],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    order_expr = sort_col.asc() if sort_order == "asc" else sort_col.desc()
    tie_breaker = Product.id.asc() if sort_order == "asc" else Product.id.desc()
    rows = query.order_by(order_expr, tie_breaker).offset(skip).limit(page_size).all()

    product_ids = [product.id for product, _, _ in rows]
    product_media_map, variant_media_map = _load_media_by_product(db, product_ids)
    variants_map = _load_variants_with_stock(db, product_ids, variant_media_map)

    items = [
        _serialize_marketplace_product(
            product,
            store,
            business,
            variants_map.get(product.id, []),
            product_media_map.get(product.id, []),
        )
        for product, store, business in rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_marketplace_product(db: Session, product_id: UUID) -> dict:
    """Fetch a single public product if its seller is approved and active."""
    row = (
        _approved_marketplace_products_query(db)
        .filter(Product.id == product_id)
        .first()
    )
    if row is None:
        raise ValueError("Product not found")

    product, store, business = row
    product_media_map, variant_media_map = _load_media_by_product(db, [product.id])
    variants_map = _load_variants_with_stock(db, [product.id], variant_media_map)
    return _serialize_marketplace_product(
        product,
        store,
        business,
        variants_map.get(product.id, []),
        product_media_map.get(product.id, []),
    )


def get_marketplace_store_by_slug(db: Session, slug: str) -> dict:
    """Fetch a public storefront profile for an approved, active seller."""
    row = (
        db.query(Store, Business)
        .join(Business, Business.id == Store.business_id)
        .filter(
            func.lower(Store.slug) == slug.strip().lower(),
            Store.status == "active",
            Business.status == "active",
            Business.approval_status == "approved",
        )
        .first()
    )
    if row is None:
        raise ValueError("Store not found")

    store, business = row
    return {
        "id": store.id,
        "business_id": business.id,
        "name": store.name,
        "slug": store.slug,
        "description": store.description,
        "logo_url": store.logo_url,
        "banner_url": store.banner_url,
    }

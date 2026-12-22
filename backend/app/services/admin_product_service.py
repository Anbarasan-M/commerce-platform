from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.business import Business
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.product_media import ProductMedia
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.models.user import User
from app.services.marketplace_catalog_service import _load_media_by_product
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)

ADMIN_PRODUCT_SORT_COLUMNS = {
    "name": Product.name,
    "status": Product.status,
    "brand": Product.brand,
    "slug": Product.slug,
}


class AdminProductNotFoundError(ValueError):
    """Raised when a product does not exist."""


class AdminProductStateConflictError(ValueError):
    """Raised when a moderation transition is invalid for the product's current status."""


def _primary_image_url(product_media: list[dict]) -> str | None:
    for item in product_media:
        if item["is_primary"]:
            return item["image_url"]
    return product_media[0]["image_url"] if product_media else None


def list_products_for_admin(
    db: Session,
    *,
    business_id: UUID | None = None,
    store_id: UUID | None = None,
    status: str | None = None,
    search: str | None = None,
    sort_by: str = "name",
    sort_order: str = "asc",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List products across all sellers for admin moderation without N+1 queries."""
    stmt = (
        select(Product)
        .join(Store, Store.id == Product.store_id)
        .join(Business, Business.id == Product.business_id)
    )
    if business_id is not None:
        stmt = stmt.where(Product.business_id == business_id)
    if store_id is not None:
        stmt = stmt.where(Product.store_id == store_id)
    if status:
        stmt = stmt.where(Product.status == status)
    if search:
        escaped = (
            search.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        stmt = stmt.where(Product.name.ilike(f"%{escaped}%", escape="\\"))

    stmt = apply_sorting(stmt, Product, ADMIN_PRODUCT_SORT_COLUMNS, sort_by, sort_order)
    products, total = paginate_select(db, stmt, page=page, page_size=page_size)
    if not products:
        return build_paginated_response([], total, page, page_size)

    product_ids = [p.id for p in products]
    biz_ids = {p.business_id for p in products}
    store_ids = {p.store_id for p in products}

    biz_map = {
        b.id: b
        for b in db.execute(select(Business).where(Business.id.in_(biz_ids)))
        .scalars()
        .all()
    }
    store_map = {
        s.id: s
        for s in db.execute(select(Store).where(Store.id.in_(store_ids)))
        .scalars()
        .all()
    }
    variant_counts = {
        pid: int(cnt)
        for pid, cnt in db.execute(
            select(ProductVariant.product_id, func.count(ProductVariant.id))
            .where(ProductVariant.product_id.in_(product_ids))
            .group_by(ProductVariant.product_id)
        ).all()
    }
    media_counts = {
        pid: int(cnt)
        for pid, cnt in db.execute(
            select(ProductMedia.product_id, func.count(ProductMedia.id))
            .where(ProductMedia.product_id.in_(product_ids))
            .group_by(ProductMedia.product_id)
        ).all()
    }
    product_media_map, _ = _load_media_by_product(db, product_ids)

    items = []
    for p in products:
        biz = biz_map[p.business_id]
        store = store_map[p.store_id]
        prod_media = product_media_map.get(p.id, [])
        items.append(
            {
                "id": p.id,
                "business_id": biz.id,
                "business_name": biz.name,
                "business_slug": biz.slug,
                "business_status": biz.status,
                "business_approval_status": biz.approval_status,
                "store_id": store.id,
                "store_name": store.name,
                "store_slug": store.slug,
                "store_status": store.status,
                "name": p.name,
                "slug": p.slug,
                "brand": p.brand,
                "status": p.status,
                "primary_image_url": _primary_image_url(prod_media),
                "media_count": media_counts.get(p.id, 0),
                "variant_count": variant_counts.get(p.id, 0),
                "moderated_by_user_id": p.moderated_by_user_id,
                "moderated_at": p.moderated_at,
                "moderation_reason": p.moderation_reason,
            }
        )
    return build_paginated_response(items, total, page, page_size)


def get_product_detail_for_admin(db: Session, product_id: UUID) -> dict:
    """Return full product details, seller metadata, media, variants, and moderation info."""
    row = db.execute(
        select(Product, Store, Business)
        .join(Store, Store.id == Product.store_id)
        .join(Business, Business.id == Product.business_id)
        .options(selectinload(Product.categories))
        .where(Product.id == product_id)
    ).one_or_none()
    if row is None:
        raise AdminProductNotFoundError("Product not found")

    product, store, biz = row
    product_media_map, variant_media_map = _load_media_by_product(db, [product.id])
    prod_media = product_media_map.get(product.id, [])

    variant_rows = db.execute(
        select(ProductVariant, Inventory)
        .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
        .where(ProductVariant.product_id == product.id)
        .order_by(ProductVariant.price.asc(), ProductVariant.id.asc())
    ).all()

    variants = []
    for variant, inv in variant_rows:
        on_hand = inv.quantity_on_hand if inv else 0
        reserved = inv.reserved_quantity if inv else 0
        variants.append(
            {
                "id": variant.id,
                "name": variant.name,
                "sku": variant.sku,
                "price": variant.price,
                "compare_at_price": variant.compare_at_price,
                "status": variant.status,
                "quantity_on_hand": on_hand,
                "reserved_quantity": reserved,
                "available_quantity": max(0, on_hand - reserved),
                "media": variant_media_map.get(variant.id, []),
            }
        )

    total_media_count = len(prod_media) + sum(len(v["media"]) for v in variants)
    return {
        "id": product.id,
        "business_id": biz.id,
        "business_name": biz.name,
        "business_slug": biz.slug,
        "business_status": biz.status,
        "business_approval_status": biz.approval_status,
        "store_id": store.id,
        "store_name": store.name,
        "store_slug": store.slug,
        "store_status": store.status,
        "name": product.name,
        "slug": product.slug,
        "brand": product.brand,
        "description": product.description,
        "status": product.status,
        "primary_image_url": _primary_image_url(prod_media),
        "media_count": total_media_count,
        "variant_count": len(variants),
        "categories": product.categories,
        "media": prod_media,
        "variants": variants,
        "moderated_by_user_id": product.moderated_by_user_id,
        "moderated_at": product.moderated_at,
        "moderation_reason": product.moderation_reason,
    }


def delist_product_for_admin(
    db: Session,
    *,
    product_id: UUID,
    reason: str,
    actor_user: User,
) -> dict:
    """Delist an active or draft product while preserving variants, media, inventory, and orders."""
    cleaned_reason = reason.strip()
    if len(cleaned_reason) < 3:
        raise ValueError("reason must be at least 3 non-whitespace characters")

    try:
        product = db.execute(
            select(Product)
            .where(Product.id == product_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if product is None:
            raise AdminProductNotFoundError("Product not found")
        if product.status == "inactive":
            raise AdminProductStateConflictError(
                "Deleted (inactive) products cannot be delisted"
            )

        product.status = "delisted"
        product.moderated_by_user_id = actor_user.id
        product.moderated_at = datetime.now(timezone.utc)
        product.moderation_reason = cleaned_reason
        db.commit()
    except Exception:
        db.rollback()
        raise

    return get_product_detail_for_admin(db, product_id)


def restore_product_for_admin(
    db: Session,
    *,
    product_id: UUID,
    target_status: str = "draft",
    reason: str | None = None,
    actor_user: User,
) -> dict:
    """Restore a delisted product back to draft or eligible active status."""
    if target_status not in {"draft", "active"}:
        raise ValueError("target_status must be 'draft' or 'active'")

    try:
        product = db.execute(
            select(Product)
            .where(Product.id == product_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if product is None:
            raise AdminProductNotFoundError("Product not found")
        if product.status != "delisted":
            raise AdminProductStateConflictError(
                f"Only delisted products can be restored (current status: '{product.status}')"
            )

        if target_status == "active":
            biz = db.get(Business, product.business_id)
            store = db.get(Store, product.store_id)
            if (
                biz is None
                or biz.status != "active"
                or biz.approval_status != "approved"
                or store is None
                or store.status != "active"
            ):
                raise PermissionError(
                    "Seller business must be active and approved and store active to restore as active"
                )
            if len((product.name or "").strip()) < 2 or len((product.slug or "").strip()) < 2:
                raise ValueError("Product name and slug must be valid before restoring as active")
            has_sellable_variant = (
                db.execute(
                    select(ProductVariant.id).where(
                        ProductVariant.product_id == product.id,
                        ProductVariant.status == "active",
                        ProductVariant.price > Decimal("0"),
                    ).limit(1)
                ).scalar_one_or_none()
                is not None
            )
            if not has_sellable_variant:
                raise ValueError(
                    "Product must have at least one active variant with positive price to restore as active"
                )

        product.status = target_status
        product.moderated_by_user_id = actor_user.id
        product.moderated_at = datetime.now(timezone.utc)
        product.moderation_reason = reason.strip() if reason and reason.strip() else None
        db.commit()
    except Exception:
        db.rollback()
        raise

    return get_product_detail_for_admin(db, product_id)

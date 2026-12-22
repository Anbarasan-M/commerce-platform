from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.product import Product
from app.models.product_media import ProductMedia
from app.models.product_variant import ProductVariant
from app.schemas.product_media import (
    ProductMediaCreate,
    ProductMediaUpdate,
    validate_safe_image_url,
)


class ProductMediaNotFoundError(ValueError):
    """Raised when the target product, variant, or media row does not exist in scope."""


class ProductMediaConflictError(ValueError):
    """Raised when a media operation violates single-primary-per-scope or uniqueness rules."""


def _load_active_product_for_seller(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    lock: bool = False,
) -> Product:
    stmt = select(Product).where(
        Product.id == product_id,
        Product.business_id == business_id,
        Product.store_id == store_id,
        Product.status != "inactive",
    )
    if lock:
        stmt = stmt.execution_options(populate_existing=True).with_for_update()
    product = db.execute(stmt).scalar_one_or_none()
    if product is None:
        raise ProductMediaNotFoundError("Product not found")
    return product


def _validate_variant_for_product(
    db: Session,
    *,
    product_id: UUID,
    variant_id: UUID,
) -> ProductVariant:
    variant = db.execute(
        select(ProductVariant).where(
            ProductVariant.id == variant_id,
            ProductVariant.product_id == product_id,
            ProductVariant.status != "inactive",
        )
    ).scalar_one_or_none()
    if variant is None:
        raise ProductMediaNotFoundError(
            "Product variant not found for this product"
        )
    return variant


def _ensure_no_primary_conflict(
    db: Session,
    *,
    product_id: UUID,
    variant_id: UUID | None,
    exclude_media_id: UUID | None = None,
) -> None:
    stmt = select(ProductMedia.id).where(
        ProductMedia.product_id == product_id,
        ProductMedia.is_primary.is_(True),
    )
    if variant_id is None:
        stmt = stmt.where(ProductMedia.variant_id.is_(None))
    else:
        stmt = stmt.where(ProductMedia.variant_id == variant_id)
    if exclude_media_id is not None:
        stmt = stmt.where(ProductMedia.id != exclude_media_id)

    conflict = db.execute(stmt.limit(1)).scalar_one_or_none()
    if conflict is not None:
        scope_label = "product" if variant_id is None else "variant"
        raise ProductMediaConflictError(
            f"A primary image already exists for this {scope_label}; unset it before setting another"
        )


def list_product_media(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID | None = None,
) -> list[ProductMedia]:
    """List media for a seller's product in deterministic display order."""
    product = _load_active_product_for_seller(
        db, business_id=business_id, store_id=store_id, product_id=product_id
    )
    stmt = select(ProductMedia).where(ProductMedia.product_id == product.id)
    if variant_id is not None:
        _validate_variant_for_product(
            db, product_id=product.id, variant_id=variant_id
        )
        stmt = stmt.where(ProductMedia.variant_id == variant_id)
    stmt = stmt.order_by(
        ProductMedia.position.asc(),
        ProductMedia.created_at.asc(),
        ProductMedia.id.asc(),
    )
    return list(db.execute(stmt).scalars().all())


def add_product_media(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    payload: ProductMediaCreate,
) -> ProductMedia:
    """Attach a validated URL-based image to a seller's product or one of its variants."""
    try:
        product = _load_active_product_for_seller(
            db,
            business_id=business_id,
            store_id=store_id,
            product_id=product_id,
            lock=True,
        )
        if payload.variant_id is not None:
            _validate_variant_for_product(
                db, product_id=product.id, variant_id=payload.variant_id
            )

        safe_url = validate_safe_image_url(payload.image_url)
        if payload.is_primary:
            _ensure_no_primary_conflict(
                db,
                product_id=product.id,
                variant_id=payload.variant_id,
            )

        media = ProductMedia(
            product_id=product.id,
            variant_id=payload.variant_id,
            image_url=safe_url,
            alt_text=payload.alt_text,
            position=payload.position,
            is_primary=payload.is_primary,
        )
        db.add(media)
        db.commit()
        db.refresh(media)
        return media
    except IntegrityError as exc:
        db.rollback()
        raise ProductMediaConflictError(
            "A primary image already exists for this scope"
        ) from exc
    except Exception:
        db.rollback()
        raise


def update_product_media(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    media_id: UUID,
    payload: ProductMediaUpdate,
) -> ProductMedia:
    """Update image metadata, ordering position, scope, or primary designation."""
    try:
        product = _load_active_product_for_seller(
            db,
            business_id=business_id,
            store_id=store_id,
            product_id=product_id,
            lock=True,
        )
        media = db.execute(
            select(ProductMedia)
            .where(
                ProductMedia.id == media_id,
                ProductMedia.product_id == product.id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if media is None:
            raise ProductMediaNotFoundError("Product media not found")

        updates = payload.model_dump(exclude_unset=True)
        next_variant_id = media.variant_id
        if "variant_id" in updates:
            next_variant_id = updates["variant_id"]
            if next_variant_id is not None:
                _validate_variant_for_product(
                    db, product_id=product.id, variant_id=next_variant_id
                )

        next_is_primary = media.is_primary
        if "is_primary" in updates:
            if updates["is_primary"] is None:
                raise ValueError("is_primary cannot be null")
            next_is_primary = bool(updates["is_primary"])

        if next_is_primary:
            _ensure_no_primary_conflict(
                db,
                product_id=product.id,
                variant_id=next_variant_id,
                exclude_media_id=media.id,
            )

        if "image_url" in updates:
            if updates["image_url"] is None:
                raise ValueError("image_url cannot be null")
            media.image_url = validate_safe_image_url(updates["image_url"])
        if "alt_text" in updates:
            media.alt_text = updates["alt_text"]
        if "position" in updates:
            if updates["position"] is None or updates["position"] < 0:
                raise ValueError("position must be a non-negative integer")
            media.position = int(updates["position"])
        if "variant_id" in updates:
            media.variant_id = next_variant_id
        if "is_primary" in updates:
            media.is_primary = next_is_primary

        db.commit()
        db.refresh(media)
        return media
    except IntegrityError as exc:
        db.rollback()
        raise ProductMediaConflictError(
            "A primary image already exists for this scope"
        ) from exc
    except Exception:
        db.rollback()
        raise


def reorder_product_media(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    ordered_ids: Sequence[UUID],
) -> list[ProductMedia]:
    """Deterministically reassign zero-based display positions across a product's media items."""
    if not ordered_ids:
        raise ValueError("ordered_ids cannot be empty")
    if len(set(ordered_ids)) != len(ordered_ids):
        raise ValueError("Duplicate media IDs are not allowed in ordered_ids")

    try:
        product = _load_active_product_for_seller(
            db,
            business_id=business_id,
            store_id=store_id,
            product_id=product_id,
            lock=True,
        )
        all_media = list(
            db.execute(
                select(ProductMedia)
                .where(ProductMedia.product_id == product.id)
                .order_by(
                    ProductMedia.position.asc(),
                    ProductMedia.created_at.asc(),
                    ProductMedia.id.asc(),
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )
        by_id = {m.id: m for m in all_media}
        missing = [mid for mid in ordered_ids if mid not in by_id]
        if missing:
            raise ProductMediaNotFoundError(
                "One or more media IDs do not belong to this product"
            )

        ordered_set = set(ordered_ids)
        final_sequence = [by_id[mid] for mid in ordered_ids] + [
            m for m in all_media if m.id not in ordered_set
        ]
        for idx, item in enumerate(final_sequence):
            item.position = idx

        db.commit()
        for item in final_sequence:
            db.refresh(item)
        return final_sequence
    except Exception:
        db.rollback()
        raise


def delete_product_media(
    db: Session,
    *,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    media_id: UUID,
) -> None:
    """Remove a media item owned by the seller's product."""
    try:
        product = _load_active_product_for_seller(
            db,
            business_id=business_id,
            store_id=store_id,
            product_id=product_id,
            lock=True,
        )
        media = db.execute(
            select(ProductMedia)
            .where(
                ProductMedia.id == media_id,
                ProductMedia.product_id == product.id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if media is None:
            raise ProductMediaNotFoundError("Product media not found")

        db.delete(media)
        db.commit()
    except Exception:
        db.rollback()
        raise

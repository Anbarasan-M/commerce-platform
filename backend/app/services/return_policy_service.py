"""Configurable return-window policy resolution, snapshot, and admin/seller CRUD service (R6-5).

Precedence:
    product -> category -> seller -> platform -> none_configured (no invented default)

Deadline & Boundary Rule (enforced from persisted OrderItem snapshot, zero policy-row locks):
    - Legacy pre-R6-5 OrderItem (`return_policy_snapshot IS NULL`): preserve legacy behavior.
    - R6-5 OrderItem with `source == "none_configured"`: no return window configured; preserve eligibility.
    - Policy with `return_window_days == 0`: non-returnable immediately upon delivery.
    - Policy with `return_window_days > 0`:
        `deadline = delivered_at (UTC) + timedelta(days=return_window_days)`
        Inclusive boundary: `now <= deadline` is eligible; `now > deadline` is rejected.
"""

from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.business import Business
from app.models.category import Category
from app.models.order_item import OrderItem
from app.models.product import Product
from app.models.return_policy import ReturnPolicy
from app.models.store import Store
from app.schemas.return_policy import ReturnPolicyCreateRequest, ReturnPolicyUpdateRequest


class ReturnPolicyNotFoundError(ValueError):
    """Raised when a return policy or scoped target entity does not exist."""


class ReturnPolicyConflictError(ValueError):
    """Raised when an active return policy overlaps another active policy at the same specificity."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _opt_utc(dt: datetime | None) -> datetime | None:
    return _ensure_utc(dt) if dt is not None else None


def _windows_overlap(
    start_a: datetime | None,
    end_a: datetime | None,
    start_b: datetime | None,
    end_b: datetime | None,
) -> bool:
    sa, ea = _opt_utc(start_a), _opt_utc(end_a)
    sb, eb = _opt_utc(start_b), _opt_utc(end_b)
    if ea is not None and sb is not None and ea <= sb:
        return False
    if eb is not None and sa is not None and eb <= sa:
        return False
    return True


def _effective_filters(as_of: datetime):
    return (
        or_(ReturnPolicy.effective_from.is_(None), ReturnPolicy.effective_from <= as_of),
        or_(ReturnPolicy.effective_until.is_(None), ReturnPolicy.effective_until > as_of),
    )


def _check_policy_conflict(
    db: Session,
    *,
    scope: str,
    business_id: UUID | None,
    category_id: UUID | None,
    product_id: UUID | None,
    effective_from: datetime | None,
    effective_until: datetime | None,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(ReturnPolicy).where(
        ReturnPolicy.is_active.is_(True),
        ReturnPolicy.scope == scope,
        (ReturnPolicy.business_id == business_id)
        if business_id is not None
        else ReturnPolicy.business_id.is_(None),
        (ReturnPolicy.category_id == category_id)
        if category_id is not None
        else ReturnPolicy.category_id.is_(None),
        (ReturnPolicy.product_id == product_id)
        if product_id is not None
        else ReturnPolicy.product_id.is_(None),
    )
    if exclude_id is not None:
        stmt = stmt.where(ReturnPolicy.id != exclude_id)

    for existing in db.execute(stmt).scalars().all():
        if _windows_overlap(
            existing.effective_from,
            existing.effective_until,
            effective_from,
            effective_until,
        ):
            raise ReturnPolicyConflictError(
                f"An overlapping active {scope} return policy already exists for this target"
            )


def resolve_return_policy(
    db: Session,
    *,
    product_id: UUID,
    category_ids: list[UUID],
    business_id: UUID,
    as_of: datetime | None = None,
) -> tuple[ReturnPolicy | None, dict]:
    """Read-only resolution following strict precedence: product -> category -> seller -> platform."""
    eff_as_of = _ensure_utc(as_of or datetime.now(timezone.utc))
    unique_cat_ids = sorted(set(category_ids), key=str)

    # 1. Product policy
    policy = (
        db.execute(
            select(ReturnPolicy)
            .where(
                ReturnPolicy.is_active.is_(True),
                ReturnPolicy.scope == "product",
                ReturnPolicy.product_id == product_id,
                and_(*_effective_filters(eff_as_of)),
            )
            .order_by(ReturnPolicy.created_at.desc(), ReturnPolicy.id.asc())
            .limit(1)
        )
        .scalars()
        .first()
    )

    # 2. Category policy (deterministic tie-break when product belongs to multiple categories:
    #    longest return window, then category_id ASC).
    if policy is None and unique_cat_ids:
        policy = (
            db.execute(
                select(ReturnPolicy)
                .where(
                    ReturnPolicy.is_active.is_(True),
                    ReturnPolicy.scope == "category",
                    ReturnPolicy.category_id.in_(unique_cat_ids),
                    and_(*_effective_filters(eff_as_of)),
                )
                .order_by(
                    ReturnPolicy.return_window_days.desc(),
                    ReturnPolicy.category_id.asc(),
                    ReturnPolicy.id.asc(),
                )
                .limit(1)
            )
            .scalars()
            .first()
        )

    # 3. Seller policy
    if policy is None:
        policy = (
            db.execute(
                select(ReturnPolicy)
                .where(
                    ReturnPolicy.is_active.is_(True),
                    ReturnPolicy.scope == "seller",
                    ReturnPolicy.business_id == business_id,
                    and_(*_effective_filters(eff_as_of)),
                )
                .order_by(ReturnPolicy.created_at.desc(), ReturnPolicy.id.asc())
                .limit(1)
            )
            .scalars()
            .first()
        )

    # 4. Platform default policy
    if policy is None:
        policy = (
            db.execute(
                select(ReturnPolicy)
                .where(
                    ReturnPolicy.is_active.is_(True),
                    ReturnPolicy.scope == "platform",
                    ReturnPolicy.business_id.is_(None),
                    ReturnPolicy.category_id.is_(None),
                    ReturnPolicy.product_id.is_(None),
                    and_(*_effective_filters(eff_as_of)),
                )
                .order_by(ReturnPolicy.created_at.desc(), ReturnPolicy.id.asc())
                .limit(1)
            )
            .scalars()
            .first()
        )

    if policy is None:
        snapshot = {
            "source": "none_configured",
            "policy_id": None,
            "scope": None,
            "return_window_days": None,
            "product_id": str(product_id),
            "business_id": str(business_id),
            "category_ids": [str(cid) for cid in unique_cat_ids],
            "effective_from": None,
            "effective_until": None,
            "snapshot_at": eff_as_of.isoformat(),
        }
        return None, snapshot

    snapshot = {
        "source": "policy",
        "policy_id": str(policy.id),
        "scope": policy.scope,
        "return_window_days": int(policy.return_window_days),
        "product_id": str(product_id),
        "business_id": str(business_id),
        "category_ids": [str(cid) for cid in unique_cat_ids],
        "effective_from": (
            _ensure_utc(policy.effective_from).isoformat()
            if policy.effective_from is not None
            else None
        ),
        "effective_until": (
            _ensure_utc(policy.effective_until).isoformat()
            if policy.effective_until is not None
            else None
        ),
        "snapshot_at": eff_as_of.isoformat(),
    }
    return policy, snapshot


def check_order_item_return_window(
    *,
    order_item: OrderItem,
    delivered_at: datetime | None,
    now: datetime | None = None,
) -> None:
    """Enforce return deadline from the persisted OrderItem snapshot only (never live rules).

    - Legacy order items (`return_policy_snapshot is None`): no deadline enforced.
    - `source == 'none_configured'`: no deadline invented; allowed.
    - `return_window_days == 0`: non-returnable immediately upon delivery.
    - `return_window_days > 0`: inclusive boundary `now <= delivered_at + timedelta(days=N)`.
    """
    snapshot = getattr(order_item, "return_policy_snapshot", None)
    if snapshot is None:
        return  # Legacy pre-R6-5 order item

    source = snapshot.get("source")
    if source == "none_configured":
        return  # No policy existed at checkout; do not invent a window

    window_days = getattr(order_item, "return_window_days", None)
    if window_days is None:
        window_days = snapshot.get("return_window_days")
    if window_days is None:
        return

    window_days = int(window_days)
    if window_days == 0:
        raise ValueError(
            f"Item {order_item.sku} is not eligible for return (0-day return policy)"
        )

    if delivered_at is None:
        raise ValueError(
            f"Cannot verify return deadline for item {order_item.sku}: missing delivery timestamp"
        )

    eff_delivered = _ensure_utc(delivered_at)
    eff_now = _ensure_utc(now or datetime.now(timezone.utc))
    deadline = eff_delivered + timedelta(days=window_days)
    if eff_now > deadline:
        raise ValueError(
            f"Return window expired for item {order_item.sku}. "
            f"Deadline was {deadline.isoformat()} ({window_days}-day policy)."
        )


def get_public_product_return_policy(db: Session, product_id: UUID) -> dict:
    """Return customer-safe effective return window summary for an active approved-seller product."""
    row = (
        db.query(Product)
        .join(Store, Store.id == Product.store_id)
        .join(Business, Business.id == Product.business_id)
        .options(selectinload(Product.categories))
        .filter(
            Product.id == product_id,
            Product.status == "active",
            Store.status == "active",
            Business.status == "active",
            Business.approval_status == "approved",
        )
        .first()
    )
    if row is None:
        raise ReturnPolicyNotFoundError("Product not found")

    cat_ids = [c.id for c in row.categories]
    policy, snap = resolve_return_policy(
        db,
        product_id=row.id,
        category_ids=cat_ids,
        business_id=row.business_id,
    )
    window = int(policy.return_window_days) if policy is not None else None
    return {
        "product_id": row.id,
        "source": snap["source"],
        "scope": snap["scope"],
        "return_window_days": window,
        "returnable": (window is None) or (window > 0),
    }


def _validate_scope_targets_exist(db: Session, data: ReturnPolicyCreateRequest) -> None:
    if data.scope == "product" and db.get(Product, data.product_id) is None:
        raise ReturnPolicyNotFoundError("Product not found")
    if data.scope == "category" and db.get(Category, data.category_id) is None:
        raise ReturnPolicyNotFoundError("Category not found")
    if data.scope == "seller" and db.get(Business, data.business_id) is None:
        raise ReturnPolicyNotFoundError("Seller business not found")


def create_return_policy(
    db: Session,
    data: ReturnPolicyCreateRequest,
    *,
    actor_user_id: UUID | None = None,
) -> ReturnPolicy:
    _validate_scope_targets_exist(db, data)
    if data.is_active:
        _check_policy_conflict(
            db,
            scope=data.scope,
            business_id=data.business_id,
            category_id=data.category_id,
            product_id=data.product_id,
            effective_from=data.effective_from,
            effective_until=data.effective_until,
        )

    policy = ReturnPolicy(
        scope=data.scope,
        business_id=data.business_id,
        category_id=data.category_id,
        product_id=data.product_id,
        return_window_days=data.return_window_days,
        is_active=data.is_active,
        effective_from=_opt_utc(data.effective_from),
        effective_until=_opt_utc(data.effective_until),
        created_by_user_id=actor_user_id,
        updated_by_user_id=actor_user_id,
    )
    db.add(policy)
    db.commit()
    db.refresh(policy)
    return policy


def list_return_policies(
    db: Session,
    *,
    scope: str | None = None,
    business_id: UUID | None = None,
    category_id: UUID | None = None,
    product_id: UUID | None = None,
    is_active: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    stmt = select(ReturnPolicy)
    if scope:
        stmt = stmt.where(ReturnPolicy.scope == scope)
    if business_id is not None:
        stmt = stmt.where(ReturnPolicy.business_id == business_id)
    if category_id is not None:
        stmt = stmt.where(ReturnPolicy.category_id == category_id)
    if product_id is not None:
        stmt = stmt.where(ReturnPolicy.product_id == product_id)
    if is_active is not None:
        stmt = stmt.where(ReturnPolicy.is_active.is_(is_active))

    total = int(
        db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    )
    total_pages = ceil(total / page_size) if total else 0
    items = (
        db.execute(
            stmt.order_by(
                ReturnPolicy.is_active.desc(),
                ReturnPolicy.created_at.desc(),
                ReturnPolicy.id.asc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_return_policy(
    db: Session,
    policy_id: UUID,
    *,
    business_id: UUID | None = None,
) -> ReturnPolicy:
    stmt = select(ReturnPolicy).where(ReturnPolicy.id == policy_id)
    if business_id is not None:
        stmt = stmt.where(
            ReturnPolicy.scope == "seller",
            ReturnPolicy.business_id == business_id,
        )
    policy = db.execute(stmt).scalar_one_or_none()
    if policy is None:
        raise ReturnPolicyNotFoundError("Return policy not found")
    return policy


def update_return_policy(
    db: Session,
    policy_id: UUID,
    data: ReturnPolicyUpdateRequest,
    *,
    actor_user_id: UUID | None = None,
    business_id: UUID | None = None,
) -> ReturnPolicy:
    stmt = select(ReturnPolicy).where(ReturnPolicy.id == policy_id)
    if business_id is not None:
        stmt = stmt.where(
            ReturnPolicy.scope == "seller",
            ReturnPolicy.business_id == business_id,
        )
    policy = db.execute(
        stmt.execution_options(populate_existing=True).with_for_update()
    ).scalar_one_or_none()
    if policy is None:
        raise ReturnPolicyNotFoundError("Return policy not found")

    patch = data.model_dump(exclude_unset=True)
    new_days = patch.get("return_window_days", policy.return_window_days)
    new_active = patch.get("is_active", policy.is_active)
    new_from = _opt_utc(patch["effective_from"]) if "effective_from" in patch else _opt_utc(policy.effective_from)
    new_until = _opt_utc(patch["effective_until"]) if "effective_until" in patch else _opt_utc(policy.effective_until)

    if new_days is None or new_days < 0:
        raise ValueError("return_window_days must be a non-negative integer")
    if new_from is not None and new_until is not None and new_until <= new_from:
        raise ValueError("effective_until must be after effective_from")

    if new_active:
        _check_policy_conflict(
            db,
            scope=policy.scope,
            business_id=policy.business_id,
            category_id=policy.category_id,
            product_id=policy.product_id,
            effective_from=new_from,
            effective_until=new_until,
            exclude_id=policy.id,
        )

    for field, value in patch.items():
        if field in {"effective_from", "effective_until"}:
            setattr(policy, field, _opt_utc(value))
        else:
            setattr(policy, field, value)
    policy.updated_by_user_id = actor_user_id

    db.commit()
    db.refresh(policy)
    return policy


def set_return_policy_active(
    db: Session,
    policy_id: UUID,
    *,
    is_active: bool,
    actor_user_id: UUID | None = None,
    business_id: UUID | None = None,
) -> ReturnPolicy:
    return update_return_policy(
        db,
        policy_id,
        ReturnPolicyUpdateRequest(is_active=is_active),
        actor_user_id=actor_user_id,
        business_id=business_id,
    )

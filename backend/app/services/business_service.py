from datetime import datetime, timezone
from decimal import Decimal
from math import ceil

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError


from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.user_role import UserRole
from app.schemas.business import BusinessCreate, BusinessUpdate


class BusinessSlugConflictError(ValueError):
    """Raised when a business slug already exists."""


def create_business(
    db: Session,
    business_data: BusinessCreate,
    owner_id
) -> Business:
    normalized_slug = business_data.slug.strip().lower()
    if len(normalized_slug) < 2:
        raise ValueError("Business slug cannot be empty")

    business = Business(
        name=business_data.name,
        slug=normalized_slug,
        description=business_data.description,
        business_type=business_data.business_type,
        country_code=business_data.country_code.upper(),
        currency=business_data.currency.upper(),
        timezone=business_data.timezone,
        status="active",
        approval_status="pending",
    )

    try:
        db.add(business)
        db.flush()

        membership = BusinessMembership(
            user_id=owner_id,
            business_id=business.id,
            role="owner",
            status="active"
        )
        db.add(membership)

        existing_seller_role = (
            db.query(UserRole)
            .filter(
                UserRole.user_id == owner_id,
                UserRole.role == "SELLER",
            )
            .first()
        )
        if existing_seller_role is None:
            db.add(UserRole(user_id=owner_id, role="SELLER"))

        db.commit()
        db.refresh(business)

    except IntegrityError:
        db.rollback()
        raise BusinessSlugConflictError("Business slug already exists")

    except Exception:
        db.rollback()
        raise

    return business

def get_user_businesses(db: Session, user_id):
    businesses = (
        db.query(Business)
        .join(
            BusinessMembership,
            Business.id == BusinessMembership.business_id
        )
        .filter(
            BusinessMembership.user_id == user_id,
            BusinessMembership.status == "active",
            Business.status == "active",
        )
        .all()
    )

    return businesses

def get_business_by_id(db: Session, business_id) -> Business | None:
    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )

    return business

def update_business(
    db: Session,
    business_id,
    business_data: BusinessUpdate
) -> Business:

    business = db.query(Business).filter(
        Business.id == business_id
    ).first()

    if not business:
        raise ValueError("Business not found")

    update_data = business_data.model_dump(exclude_unset=True)

    if "name" in update_data:
        if update_data["name"] is None or not update_data["name"].strip():
            raise ValueError("Business name cannot be empty")

        update_data["name"] = update_data["name"].strip()

    if "slug" in update_data:
        if update_data["slug"] is None or not update_data["slug"].strip():
            raise ValueError("Business slug cannot be empty")

        update_data["slug"] = update_data["slug"].strip().lower()

    if "country_code" in update_data and update_data["country_code"]:
        update_data["country_code"] = update_data["country_code"].upper()

    if "currency" in update_data and update_data["currency"]:
        update_data["currency"] = update_data["currency"].upper()

    for field, value in update_data.items():
        setattr(business, field, value)

    try:
        db.commit()
        db.refresh(business)

    except IntegrityError:
        db.rollback()
        raise BusinessSlugConflictError("Business slug already exists")

    except Exception:
        db.rollback()
        raise

    return business

def deactivate_business(db: Session, business_id) -> Business:

    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )

    if not business:
        raise ValueError("Business not found")

    if business.status == "inactive":
        raise ValueError("Business is already inactive")

    try:
        business.status = "inactive"

        db.commit()
        db.refresh(business)

    except Exception:
        db.rollback()
        raise

    return business


def list_sellers_for_admin(
    db: Session,
    *,
    approval_status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List seller businesses for marketplace admin review."""
    query = db.query(Business)
    if approval_status:
        query = query.filter(Business.approval_status == approval_status)

    total = query.count()
    total_pages = ceil(total / page_size) if total else 0
    skip = (page - 1) * page_size
    items = (
        query.order_by(Business.name.asc(), Business.id.asc())
        .offset(skip)
        .limit(page_size)
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def approve_seller(
    db: Session,
    *,
    business_id,
    admin_user_id,
    default_commission_rate: Decimal | None = None,
) -> Business:
    """Approve a seller business to operate on the marketplace."""
    business = db.query(Business).filter(Business.id == business_id).first()
    if not business:
        raise ValueError("Seller business not found")
    if business.status != "active":
        raise ValueError("Cannot approve an inactive business")

    business.approval_status = "approved"
    business.approved_at = datetime.now(timezone.utc)
    business.approved_by_user_id = admin_user_id
    business.rejection_reason = None
    if default_commission_rate is not None:
        business.default_commission_rate = default_commission_rate

    db.commit()
    db.refresh(business)
    return business


def reject_seller(
    db: Session,
    *,
    business_id,
    reason: str,
) -> Business:
    """Reject a pending seller application."""
    business = db.query(Business).filter(Business.id == business_id).first()
    if not business:
        raise ValueError("Seller business not found")
    if business.approval_status == "approved":
        raise ValueError("Use suspend for an already approved seller")

    business.approval_status = "rejected"
    business.rejection_reason = reason.strip()
    db.commit()
    db.refresh(business)
    return business


def suspend_seller(
    db: Session,
    *,
    business_id,
    reason: str,
) -> Business:
    """Suspend an active/approved seller from marketplace discovery and checkout."""
    business = db.query(Business).filter(Business.id == business_id).first()
    if not business:
        raise ValueError("Seller business not found")

    business.approval_status = "suspended"
    business.rejection_reason = reason.strip()
    db.commit()
    db.refresh(business)
    return business
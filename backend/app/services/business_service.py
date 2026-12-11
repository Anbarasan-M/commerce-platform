from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError


from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.schemas.business import BusinessCreate, BusinessUpdate

def create_business(
    db: Session,
    business_data: BusinessCreate,
    owner_id
) -> Business:

    business = Business(
        name=business_data.name,
        slug=business_data.slug.strip().lower(),
        description=business_data.description,
        business_type=business_data.business_type,
        country_code=business_data.country_code.upper(),
        currency=business_data.currency.upper(),
        timezone=business_data.timezone,
        status="active"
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
        db.commit()
        db.refresh(business)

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
        raise ValueError("Business slug already exists")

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
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.schemas.business import BusinessCreate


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
        .filter(BusinessMembership.user_id == user_id)
        .all()
    )

    return businesses
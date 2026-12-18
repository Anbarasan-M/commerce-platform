from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.user import User
from app.schemas.customer import MarketplaceCustomerUpdate


def get_or_create_marketplace_customer(
    db: Session,
    user: User,
) -> Customer:
    """Return the marketplace-wide Customer profile for a registered user."""
    customer = (
        db.query(Customer)
        .filter(Customer.user_id == user.id)
        .first()
    )
    if customer is not None:
        return customer

    customer = Customer(
        business_id=None,
        user_id=user.id,
        first_name=user.first_name,
        last_name=user.last_name or user.first_name,
        email=user.email.strip().lower(),
        phone=user.phone,
        status="active",
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    return customer


def update_marketplace_customer_profile(
    db: Session,
    user: User,
    data: MarketplaceCustomerUpdate,
) -> Customer:
    """Update the authenticated user's own marketplace Customer profile."""
    customer = get_or_create_marketplace_customer(db, user)
    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(customer, field, value)
    db.commit()
    db.refresh(customer)
    return customer

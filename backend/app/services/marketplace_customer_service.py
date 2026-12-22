from sqlalchemy import select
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
    """Update the authenticated user's own marketplace Customer profile and sync User atomically.

    Lock order: User -> Customer (R5 identity hierarchy).
    """
    update_data = data.model_dump(exclude_unset=True)
    try:
        locked_user = db.execute(
            select(User)
            .where(User.id == user.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if locked_user is None:
            raise LookupError("User not found")

        customer = db.execute(
            select(Customer)
            .where(Customer.user_id == locked_user.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if customer is None:
            customer = Customer(
                business_id=None,
                user_id=locked_user.id,
                first_name=locked_user.first_name,
                last_name=locked_user.last_name or locked_user.first_name,
                email=locked_user.email.strip().lower(),
                phone=locked_user.phone,
                status="active",
            )
            db.add(customer)
            db.flush()

        for field, value in update_data.items():
            setattr(customer, field, value)
            if field in {"first_name", "last_name", "phone"}:
                setattr(locked_user, field, value)

        db.commit()
        db.refresh(customer)
        return customer
    except Exception:
        db.rollback()
        raise

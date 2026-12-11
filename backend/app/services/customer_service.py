from uuid import UUID

from sqlalchemy.orm import Session

from app.models.customer import Customer


def create_customer(
    db: Session,
    business_id: UUID,
    data
):

    customer_data = data.model_dump()

    if customer_data.get("email"):
        customer_data["email"] = customer_data["email"].lower()

    customer = Customer(
        business_id=business_id,
        **customer_data
    )

    try:
        db.add(customer)
        db.commit()
        db.refresh(customer)

        return customer

    except Exception:
        db.rollback()
        raise


def get_customers(
    db: Session,
    business_id: UUID,
    search: str | None = None,
    skip: int = 0,
    limit: int = 20
):

    query = db.query(Customer).filter(
        Customer.business_id == business_id
    )

    if search:
        escaped = (
            search.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        search_term = f"%{escaped}%"

        query = query.filter(
            (Customer.first_name.ilike(search_term, escape="\\"))
            | (Customer.last_name.ilike(search_term, escape="\\"))
            | (Customer.email.ilike(search_term, escape="\\"))
            | (Customer.phone.ilike(search_term, escape="\\"))
        )

    return (
        query
        .order_by(Customer.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )


def get_customer_by_id(
    db: Session,
    business_id: UUID,
    customer_id: UUID
):

    customer = (
        db.query(Customer)
        .filter(
            Customer.id == customer_id,
            Customer.business_id == business_id
        )
        .first()
    )

    if not customer:
        raise ValueError("Customer not found")

    return customer


def update_customer(
    db: Session,
    business_id: UUID,
    customer_id: UUID,
    data
):

    customer = get_customer_by_id(
        db,
        business_id,
        customer_id
    )

    update_data = data.model_dump(exclude_unset=True)

    if "email" in update_data and update_data["email"]:
        update_data["email"] = update_data["email"].lower()

    if "status" in update_data:
        if update_data["status"] not in {"active", "inactive"}:
            raise ValueError("Invalid customer status")

    for field, value in update_data.items():
        setattr(customer, field, value)

    try:
        db.commit()
        db.refresh(customer)

        return customer

    except Exception:
        db.rollback()
        raise


def deactivate_customer(
    db: Session,
    business_id: UUID,
    customer_id: UUID
):

    customer = get_customer_by_id(
        db,
        business_id,
        customer_id
    )

    customer.status = "inactive"

    db.commit()

    return customer
"""Customer saved address book service.

Lock Order (R5 identity hierarchy):
    Customer (id) -> CustomerAddress (id ASC)

Historical Order.shipping_address JSON snapshots are never modified when saved
addresses are updated or deleted.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.customer_address import CustomerAddress
from app.schemas.customer_address import CustomerAddressCreate, CustomerAddressUpdate


def _lock_customer_and_addresses(
    db: Session,
    customer_id: UUID,
) -> list[CustomerAddress]:
    """Lock the owning Customer row and all its addresses in canonical ascending id order."""
    customer = db.execute(
        select(Customer)
        .where(Customer.id == customer_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if customer is None:
        raise LookupError("Customer profile not found")

    return list(
        db.execute(
            select(CustomerAddress)
            .where(CustomerAddress.customer_id == customer_id)
            .order_by(CustomerAddress.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()
    )


def list_customer_addresses(
    db: Session,
    *,
    customer_id: UUID,
) -> list[CustomerAddress]:
    return list(
        db.execute(
            select(CustomerAddress)
            .where(CustomerAddress.customer_id == customer_id)
            .order_by(
                CustomerAddress.is_default_shipping.desc(),
                CustomerAddress.is_default_billing.desc(),
                CustomerAddress.created_at.desc(),
                CustomerAddress.id.asc(),
            )
        ).scalars().all()
    )


def get_customer_address(
    db: Session,
    *,
    customer_id: UUID,
    address_id: UUID,
) -> CustomerAddress:
    address = db.execute(
        select(CustomerAddress).where(
            CustomerAddress.id == address_id,
            CustomerAddress.customer_id == customer_id,
        )
    ).scalar_one_or_none()
    if address is None:
        raise LookupError("Address not found")
    return address


def create_customer_address(
    db: Session,
    *,
    customer_id: UUID,
    data: CustomerAddressCreate,
) -> CustomerAddress:
    try:
        existing = _lock_customer_and_addresses(db, customer_id)

        if data.is_default_shipping:
            for addr in existing:
                if addr.is_default_shipping:
                    addr.is_default_shipping = False
        if data.is_default_billing:
            for addr in existing:
                if addr.is_default_billing:
                    addr.is_default_billing = False
        db.flush()

        address = CustomerAddress(
            customer_id=customer_id,
            full_name=data.full_name,
            phone_number=data.phone_number,
            address_line_1=data.address_line_1,
            address_line_2=data.address_line_2,
            landmark=data.landmark,
            city=data.city,
            state_province=data.state_province,
            postal_code=data.postal_code,
            country_code=data.country_code,
            address_label=data.address_label,
            is_default_shipping=data.is_default_shipping,
            is_default_billing=data.is_default_billing,
        )
        db.add(address)
        db.commit()
        db.refresh(address)
        return address
    except IntegrityError:
        db.rollback()
        raise ValueError("Concurrent default address conflict; please retry")
    except (LookupError, ValueError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def update_customer_address(
    db: Session,
    *,
    customer_id: UUID,
    address_id: UUID,
    data: CustomerAddressUpdate,
) -> CustomerAddress:
    payload = data.model_dump(exclude_unset=True)
    try:
        existing = _lock_customer_and_addresses(db, customer_id)
        target = next((addr for addr in existing if addr.id == address_id), None)
        if target is None:
            raise LookupError("Address not found")

        if payload.get("is_default_shipping") is True:
            for addr in existing:
                if addr.id != target.id and addr.is_default_shipping:
                    addr.is_default_shipping = False
        if payload.get("is_default_billing") is True:
            for addr in existing:
                if addr.id != target.id and addr.is_default_billing:
                    addr.is_default_billing = False
        db.flush()

        for field, value in payload.items():
            setattr(target, field, value)

        # Re-validate country-specific Indian PIN code when either field changes.
        if target.country_code == "IN":
            import re
            if not re.fullmatch(r"[1-9][0-9]{5}", target.postal_code):
                raise ValueError("Indian postal code must be a valid 6-digit PIN code")

        db.commit()
        db.refresh(target)
        return target
    except IntegrityError:
        db.rollback()
        raise ValueError("Concurrent default address conflict; please retry")
    except (LookupError, ValueError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def delete_customer_address(
    db: Session,
    *,
    customer_id: UUID,
    address_id: UUID,
) -> None:
    try:
        existing = _lock_customer_and_addresses(db, customer_id)
        target = next((addr for addr in existing if addr.id == address_id), None)
        if target is None:
            raise LookupError("Address not found")

        db.delete(target)
        db.commit()
    except LookupError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def set_default_shipping_address(
    db: Session,
    *,
    customer_id: UUID,
    address_id: UUID,
) -> CustomerAddress:
    try:
        existing = _lock_customer_and_addresses(db, customer_id)
        target = next((addr for addr in existing if addr.id == address_id), None)
        if target is None:
            raise LookupError("Address not found")

        for addr in existing:
            if addr.id != target.id and addr.is_default_shipping:
                addr.is_default_shipping = False
        db.flush()
        target.is_default_shipping = True
        db.commit()
        db.refresh(target)
        return target
    except IntegrityError:
        db.rollback()
        raise ValueError("Concurrent default address conflict; please retry")
    except LookupError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def set_default_billing_address(
    db: Session,
    *,
    customer_id: UUID,
    address_id: UUID,
) -> CustomerAddress:
    try:
        existing = _lock_customer_and_addresses(db, customer_id)
        target = next((addr for addr in existing if addr.id == address_id), None)
        if target is None:
            raise LookupError("Address not found")

        for addr in existing:
            if addr.id != target.id and addr.is_default_billing:
                addr.is_default_billing = False
        db.flush()
        target.is_default_billing = True
        db.commit()
        db.refresh(target)
        return target
    except IntegrityError:
        db.rollback()
        raise ValueError("Concurrent default address conflict; please retry")
    except LookupError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

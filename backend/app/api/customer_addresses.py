from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.customer_address import (
    CustomerAddressCreate,
    CustomerAddressResponse,
    CustomerAddressUpdate,
)
from app.services.customer_address_service import (
    create_customer_address,
    delete_customer_address,
    get_customer_address,
    list_customer_addresses,
    set_default_billing_address,
    set_default_shipping_address,
    update_customer_address,
)
from app.services.marketplace_customer_service import get_or_create_marketplace_customer

router = APIRouter(
    prefix="/customers/me/addresses",
    tags=["Customer Addresses"],
)


@router.post(
    "",
    response_model=CustomerAddressResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_my_address(
    payload: CustomerAddressCreate,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return create_customer_address(db, customer_id=customer.id, data=payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("", response_model=list[CustomerAddressResponse])
def list_my_addresses(
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    return list_customer_addresses(db, customer_id=customer.id)


@router.get("/{address_id}", response_model=CustomerAddressResponse)
def get_my_address(
    address_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return get_customer_address(db, customer_id=customer.id, address_id=address_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.patch("/{address_id}", response_model=CustomerAddressResponse)
def update_my_address(
    address_id: UUID,
    payload: CustomerAddressUpdate,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return update_customer_address(
            db,
            customer_id=customer.id,
            address_id=address_id,
            data=payload,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if "concurrent" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))


@router.delete("/{address_id}")
def delete_my_address(
    address_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        delete_customer_address(db, customer_id=customer.id, address_id=address_id)
        return {"message": "Address deleted successfully"}
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post(
    "/{address_id}/default-shipping",
    response_model=CustomerAddressResponse,
)
def mark_default_shipping(
    address_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return set_default_shipping_address(
            db, customer_id=customer.id, address_id=address_id
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post(
    "/{address_id}/default-billing",
    response_model=CustomerAddressResponse,
)
def mark_default_billing(
    address_id: UUID,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    customer = get_or_create_marketplace_customer(db, current_user)
    try:
        return set_default_billing_address(
            db, customer_id=customer.id, address_id=address_id
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

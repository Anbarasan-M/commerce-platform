import logging
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)

from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.api.dependencies import (
    get_current_business_membership,
)

from app.schemas.customer import (
    CustomerCreate,
    CustomerUpdate,
    CustomerResponse,
)

from app.services.customer_service import (
    create_customer,
    get_customers,
    get_customer_by_id,
    update_customer,
    deactivate_customer,
)


router = APIRouter(
    prefix="/businesses",
    tags=["Customers"]
)


def check_admin_role(membership):

    if membership.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions"
        )


@router.post(
    "/{business_id}/customers",
    response_model=CustomerResponse,
    status_code=status.HTTP_201_CREATED
)
def create(
    business_id: UUID,
    payload: CustomerCreate,
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db)
):

    check_admin_role(membership)

    try:
        return create_customer(
            db,
            business_id,
            payload
        )

    except Exception:
        logging.getLogger(__name__).exception(
            "Customer creation failed",
            extra={"business_id": str(business_id)},
        )
        raise HTTPException(
            status_code=409,
            detail="Could not create customer. Check whether the email already exists."
        )


@router.get(
    "/{business_id}/customers",
    response_model=list[CustomerResponse]
)
def list_customers(
    business_id: UUID,
    search: str | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db)
):

    return get_customers(
        db,
        business_id,
        search,
        skip,
        limit
    )


@router.get(
    "/{business_id}/customers/{customer_id}",
    response_model=CustomerResponse
)
def get_customer(
    business_id: UUID,
    customer_id: UUID,
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db)
):

    try:
        return get_customer_by_id(
            db,
            business_id,
            customer_id
        )

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error)
        )


@router.patch(
    "/{business_id}/customers/{customer_id}",
    response_model=CustomerResponse
)
def update(
    business_id: UUID,
    customer_id: UUID,
    payload: CustomerUpdate,
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db)
):

    check_admin_role(membership)

    try:
        return update_customer(
            db,
            business_id,
            customer_id,
            payload
        )

    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error)
        )


@router.delete(
    "/{business_id}/customers/{customer_id}"
)
def deactivate(
    business_id: UUID,
    customer_id: UUID,
    membership=Depends(get_current_business_membership),
    db: Session = Depends(get_db)
):

    check_admin_role(membership)

    try:
        deactivate_customer(
            db,
            business_id,
            customer_id
        )

        return {
            "message": "Customer deactivated successfully"
        }

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error)
        )
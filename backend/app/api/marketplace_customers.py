from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.dependencies import require_platform_role
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.customer import CustomerResponse, MarketplaceCustomerUpdate
from app.services.marketplace_customer_service import (
    get_or_create_marketplace_customer,
    update_marketplace_customer_profile,
)

router = APIRouter(
    prefix="/marketplace/customers",
    tags=["Marketplace Customers"],
)


@router.get("/me", response_model=CustomerResponse)
def get_my_customer_profile(
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Get or initialize the authenticated customer's marketplace profile."""
    return get_or_create_marketplace_customer(db, current_user)


@router.patch("/me", response_model=CustomerResponse)
def update_my_customer_profile(
    payload: MarketplaceCustomerUpdate,
    current_user: User = Depends(require_platform_role(["CUSTOMER"])),
    db: Session = Depends(get_db),
):
    """Update the authenticated customer's marketplace profile."""
    return update_marketplace_customer_profile(db, current_user, payload)

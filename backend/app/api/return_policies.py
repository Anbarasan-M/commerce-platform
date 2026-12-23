from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_business_membership, require_business_role
from app.database.dependencies import get_db
from app.models.business_membership import BusinessMembership
from app.schemas.return_policy import (
    PublicReturnPolicyResponse,
    ReturnPolicyCreateRequest,
    ReturnPolicyListResponse,
    ReturnPolicyResponse,
    ReturnPolicyUpdateRequest,
    SellerReturnPolicyCreateRequest,
)
from app.services.return_policy_service import (
    ReturnPolicyConflictError,
    ReturnPolicyNotFoundError,
    create_return_policy,
    get_public_product_return_policy,
    list_return_policies,
    set_return_policy_active,
    update_return_policy,
)

router = APIRouter(tags=["Return Policies"])


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, ReturnPolicyNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ReturnPolicyConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/businesses/{business_id}/return-policy",
    response_model=ReturnPolicyListResponse,
)
def list_seller_return_policies(
    business_id: UUID,
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    membership: BusinessMembership = Depends(get_current_business_membership),
    db: Session = Depends(get_db),
):
    return list_return_policies(
        db,
        scope="seller",
        business_id=membership.business_id,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/businesses/{business_id}/return-policy",
    response_model=ReturnPolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_seller_return_policy(
    business_id: UUID,
    payload: SellerReturnPolicyCreateRequest,
    membership: BusinessMembership = Depends(require_business_role(["owner", "admin"])),
    db: Session = Depends(get_db),
):
    full_payload = ReturnPolicyCreateRequest(
        scope="seller",
        business_id=membership.business_id,
        return_window_days=payload.return_window_days,
        is_active=payload.is_active,
        effective_from=payload.effective_from,
        effective_until=payload.effective_until,
    )
    try:
        return create_return_policy(
            db, full_payload, actor_user_id=membership.user_id
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.patch(
    "/businesses/{business_id}/return-policy/{policy_id}",
    response_model=ReturnPolicyResponse,
)
def update_seller_return_policy(
    business_id: UUID,
    policy_id: UUID,
    payload: ReturnPolicyUpdateRequest,
    membership: BusinessMembership = Depends(require_business_role(["owner", "admin"])),
    db: Session = Depends(get_db),
):
    try:
        return update_return_policy(
            db,
            policy_id,
            payload,
            actor_user_id=membership.user_id,
            business_id=membership.business_id,
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post(
    "/businesses/{business_id}/return-policy/{policy_id}/activate",
    response_model=ReturnPolicyResponse,
)
def activate_seller_return_policy(
    business_id: UUID,
    policy_id: UUID,
    membership: BusinessMembership = Depends(require_business_role(["owner", "admin"])),
    db: Session = Depends(get_db),
):
    try:
        return set_return_policy_active(
            db,
            policy_id,
            is_active=True,
            actor_user_id=membership.user_id,
            business_id=membership.business_id,
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post(
    "/businesses/{business_id}/return-policy/{policy_id}/deactivate",
    response_model=ReturnPolicyResponse,
)
def deactivate_seller_return_policy(
    business_id: UUID,
    policy_id: UUID,
    membership: BusinessMembership = Depends(require_business_role(["owner", "admin"])),
    db: Session = Depends(get_db),
):
    try:
        return set_return_policy_active(
            db,
            policy_id,
            is_active=False,
            actor_user_id=membership.user_id,
            business_id=membership.business_id,
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.get(
    "/marketplace/products/{product_id}/return-policy",
    response_model=PublicReturnPolicyResponse,
)
def get_marketplace_product_return_policy(
    product_id: UUID,
    db: Session = Depends(get_db),
):
    try:
        return get_public_product_return_policy(db, product_id)
    except ReturnPolicyNotFoundError as exc:
        raise _http_err(exc)

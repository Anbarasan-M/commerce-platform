from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.return_policy import (
    ReturnPolicyCreateRequest,
    ReturnPolicyListResponse,
    ReturnPolicyResponse,
    ReturnPolicyUpdateRequest,
)
from app.services.return_policy_service import (
    ReturnPolicyConflictError,
    ReturnPolicyNotFoundError,
    create_return_policy,
    get_return_policy,
    list_return_policies,
    set_return_policy_active,
    update_return_policy,
)

router = APIRouter(
    prefix="/admin/return-policies",
    tags=["Marketplace Admin - Return Policies"],
)


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, ReturnPolicyNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ReturnPolicyConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("", response_model=ReturnPolicyResponse, status_code=status.HTTP_201_CREATED)
def create_admin_return_policy(
    payload: ReturnPolicyCreateRequest,
    admin_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return create_return_policy(db, payload, actor_user_id=admin_user.id)
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.get("", response_model=ReturnPolicyListResponse)
def list_admin_return_policies(
    scope: Literal["product", "category", "seller", "platform"] | None = Query(default=None),
    business_id: UUID | None = Query(default=None),
    category_id: UUID | None = Query(default=None),
    product_id: UUID | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    return list_return_policies(
        db,
        scope=scope,
        business_id=business_id,
        category_id=category_id,
        product_id=product_id,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@router.get("/{policy_id}", response_model=ReturnPolicyResponse)
def get_admin_return_policy(
    policy_id: UUID,
    _: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return get_return_policy(db, policy_id)
    except ReturnPolicyNotFoundError as exc:
        raise _http_err(exc)


@router.patch("/{policy_id}", response_model=ReturnPolicyResponse)
def update_admin_return_policy(
    policy_id: UUID,
    payload: ReturnPolicyUpdateRequest,
    admin_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return update_return_policy(db, policy_id, payload, actor_user_id=admin_user.id)
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{policy_id}/activate", response_model=ReturnPolicyResponse)
def activate_admin_return_policy(
    policy_id: UUID,
    admin_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_return_policy_active(
            db, policy_id, is_active=True, actor_user_id=admin_user.id
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)


@router.post("/{policy_id}/deactivate", response_model=ReturnPolicyResponse)
def deactivate_admin_return_policy(
    policy_id: UUID,
    admin_user: User = Depends(require_active_marketplace_admin),
    db: Session = Depends(get_db),
):
    try:
        return set_return_policy_active(
            db, policy_id, is_active=False, actor_user_id=admin_user.id
        )
    except (ReturnPolicyNotFoundError, ReturnPolicyConflictError, ValueError) as exc:
        raise _http_err(exc)

from uuid import UUID
import logging

from fastapi import (
    Depends,
    Header,
    HTTPException,
    status,
)

from fastapi.security import (
    HTTPBearer,
    HTTPAuthorizationCredentials,
)

from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.core.jwt import decode_access_token

from app.models.user import User
from app.models.business_membership import BusinessMembership
from app.models.business import Business
from app.models.store import Store

from app.services.cart_service import get_active_cart


logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer()
optional_bearer_scheme = HTTPBearer(auto_error=False)


def _resolve_user_from_bearer_token(
    credentials: HTTPAuthorizationCredentials,
    db: Session,
) -> User:
    token = credentials.credentials
    payload = decode_access_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id_raw = payload.get("sub")
    try:
        user_id = UUID(user_id_raw) if user_id_raw else None
    except ValueError:
        user_id = None

    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # DB-backed, multi-container access-token revocation via monotonic User.token_version.
    # Legacy tokens issued before R5 lack "ver" and default to 0 until the first revocation event.
    token_ver = payload.get("ver", 0)
    if isinstance(token_ver, bool) or not isinstance(token_ver, int) or token_ver != user.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    user = _resolve_user_from_bearer_token(credentials, db)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_optional_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """Resolve authenticated user when a Bearer token is provided; otherwise return None."""
    if credentials is None:
        return None
    return get_current_user(credentials=credentials, db=db)


def require_platform_role(allowed_roles: list[str] | tuple[str, ...]):
    """Require the authenticated user to hold at least one of the given platform roles."""

    def platform_role_checker(
        current_user: User = Depends(get_current_user),
    ) -> User:
        if not any(role in allowed_roles for role in current_user.role_names):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return current_user

    return platform_role_checker


require_marketplace_admin = require_platform_role(["MARKETPLACE_ADMIN"])


def require_active_marketplace_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """
    Require a valid JWT identifying an active MARKETPLACE_ADMIN user.
    Returns HTTP 401 for missing/invalid tokens and HTTP 403 for inactive users or non-admin roles.
    """
    user = _resolve_user_from_bearer_token(credentials, db)
    if not user.is_active:
        logger.warning(
            "Blocked inactive user access to marketplace admin endpoint",
            extra={"user_id": str(user.id), "reason": "inactive_user"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account cannot perform marketplace admin actions",
        )
    if "MARKETPLACE_ADMIN" not in user.role_names:
        logger.warning(
            "Blocked non-admin user access to marketplace admin endpoint",
            extra={"user_id": str(user.id), "reason": "missing_marketplace_admin_role"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to perform this action",
        )
    return user


def get_current_business_membership(
    business_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
) -> BusinessMembership:

    membership = (
        db.query(BusinessMembership)
        .filter(
            BusinessMembership.business_id == business_id,
            BusinessMembership.user_id == current_user.id,
            BusinessMembership.status == "active"
        )
        .first()
    )

    if membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this business"
        )

    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )

    if business is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Business not found"
        )

    if business.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This business is inactive"
        )

    return membership


def require_business_role(allowed_roles: list[str]):

    def role_checker(
        membership: BusinessMembership = Depends(
            get_current_business_membership
        )
    ):

        if membership.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to perform this action"
            )

        return membership

    return role_checker


def get_active_store(
    business_id: UUID,
    store_id: UUID,
    membership: BusinessMembership = Depends(
        get_current_business_membership
    ),
    db: Session = Depends(get_db)
) -> Store:

    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == membership.business_id
        )
        .first()
    )

    if store is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Store not found"
        )

    if store.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This store is inactive"
        )

    return store


def get_current_cart(
    business_id: UUID,
    store_id: UUID,
    session_id: UUID = Header(
        alias="X-Cart-Session"
    ),
    db: Session = Depends(get_db)
):

    try:

        cart = get_active_cart(
            db,
            business_id,
            store_id,
            session_id
        )

        return cart

    except LookupError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )

    except PermissionError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(error)
        )

    except ValueError as error:

        status_code = (
            410
            if "expired" in str(error).lower()
            else 404
        )

        raise HTTPException(
            status_code=status_code,
            detail=str(error)
        )
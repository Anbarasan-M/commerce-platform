import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.core.config import settings
from app.core.jwt import create_access_token
from app.core.rate_limit import rate_limit_auth
from app.database.dependencies import get_db
from app.models.user import User
from app.schemas.user import (
    ChangePasswordRequest,
    EmailVerificationConfirmRequest,
    LogoutRequest,
    MessageResponse,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RefreshTokenRequest,
    TokenPairResponse,
    UserCreate,
    UserLogin,
    UserProfileUpdate,
    UserResponse,
)
from app.services.auth_service import authenticate_user
from app.services.auth_token_service import (
    AuthenticationFailedError,
    CrossUserTokenError,
    RefreshTokenReuseError,
    change_user_password,
    confirm_email_verification,
    confirm_password_reset,
    issue_refresh_token,
    logout_session,
    request_email_verification,
    request_password_reset,
    rotate_refresh_token,
)
from app.services.user_service import create_user, update_user_profile

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_auth)],
)
def register_user(
    user_data: UserCreate,
    db: Session = Depends(get_db),
):
    try:
        user = create_user(db, user_data)
        logger.info(
            "User registered",
            extra={"user_id": str(user.id)},
        )
        return user

    except ValueError as error:
        logger.warning("User registration rejected: %s", error)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(error),
        )


@router.post(
    "/login",
    response_model=TokenPairResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def login_user(
    login_data: UserLogin,
    db: Session = Depends(get_db),
):
    user = authenticate_user(
        db,
        login_data.email,
        login_data.password,
    )

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = create_access_token(
        str(user.id),
        roles=user.role_names,
        token_version=user.token_version,
    )
    _, raw_refresh_token = issue_refresh_token(
        db,
        user,
        session_label=login_data.session_label,
    )

    return {
        "access_token": access_token,
        "refresh_token": raw_refresh_token,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post(
    "/refresh",
    response_model=TokenPairResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def refresh_tokens(
    payload: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    try:
        return rotate_refresh_token(
            db,
            payload.refresh_token,
            session_label=payload.session_label,
        )
    except (RefreshTokenReuseError, AuthenticationFailedError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post(
    "/logout",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def logout_user(
    payload: LogoutRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        logout_session(
            db,
            current_user_id=current_user.id,
            raw_refresh_token=payload.refresh_token if payload is not None else None,
        )
        return {"message": "Logged out successfully"}
    except CrossUserTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except AuthenticationFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post(
    "/change-password",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        change_user_password(
            db,
            user_id=current_user.id,
            current_password=payload.current_password,
            new_password=payload.new_password,
        )
        return {"message": "Password changed successfully. Please sign in again."}
    except AuthenticationFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.post(
    "/password-reset/request",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def password_reset_request(
    payload: PasswordResetRequest,
    db: Session = Depends(get_db),
):
    request_password_reset(db, email=str(payload.email))
    return {
        "message": "If an account exists for this email, a password reset link has been initiated."
    }


@router.post(
    "/password-reset/confirm",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def password_reset_confirm(
    payload: PasswordResetConfirmRequest,
    db: Session = Depends(get_db),
):
    try:
        confirm_password_reset(
            db,
            raw_token=payload.token,
            new_password=payload.new_password,
        )
        return {"message": "Password has been reset successfully. Please sign in again."}
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.post(
    "/email-verification/request",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def email_verification_request(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        request_email_verification(db, user_id=current_user.id)
        return {
            "message": "If your email is not yet verified, a verification link has been initiated."
        }
    except AuthenticationFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post(
    "/email-verification/confirm",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit_auth)],
)
def email_verification_confirm(
    payload: EmailVerificationConfirmRequest,
    db: Session = Depends(get_db),
):
    try:
        confirm_email_verification(db, raw_token=payload.token)
        return {"message": "Email address verified successfully."}
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.get("/me", response_model=UserResponse)
def get_my_profile(
    current_user: User = Depends(get_current_user),
):
    return current_user


@router.patch("/me", response_model=UserResponse)
def update_my_profile(
    payload: UserProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return update_user_profile(db, user_id=current_user.id, data=payload)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except ValueError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if "already exists" in str(exc).lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc))

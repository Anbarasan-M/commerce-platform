import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.dependencies import get_db

from app.schemas.user import UserCreate, UserResponse, UserLogin

from app.services.user_service import create_user
from app.services.auth_service import authenticate_user

from app.core.jwt import create_access_token
from app.core.rate_limit import rate_limit_auth

from app.api.dependencies import get_current_user

from app.models.user import User

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_auth)],
)
def register_user(
    user_data: UserCreate,
    db: Session = Depends(get_db)
):
    try:
        user = create_user(db, user_data)
        logging.getLogger(__name__).info(
            "User registered",
            extra={"user_id": str(user.id)},
        )
        return user

    except ValueError as error:
        logging.getLogger(__name__).warning("User registration rejected: %s", error)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(error)
        )
        
@router.post("/login", dependencies=[Depends(rate_limit_auth)])
def login_user(
    login_data: UserLogin,
    db: Session = Depends(get_db)
):
    user = authenticate_user(
        db,
        login_data.email,
        login_data.password
    )

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"}
        )

    access_token = create_access_token(
        str(user.id),
        roles=user.role_names,
    )

    return {
        "access_token": access_token,
        "token_type": "bearer"
    }
    
@router.get("/me", response_model=UserResponse)
def get_my_profile(
    current_user: User = Depends(get_current_user)
):
    return current_user
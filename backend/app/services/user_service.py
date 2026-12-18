from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.user import UserCreate
from app.core.security import hash_password


def create_user(db: Session, user_data: UserCreate) -> User:
    email = str(user_data.email).strip().lower()

    existing_user = db.query(User).filter(
        User.email == email
    ).first()

    if existing_user:
        raise ValueError("An account with this email already exists")

    hashed_password = hash_password(user_data.password)

    user = User(
        first_name=user_data.first_name,
        last_name=user_data.last_name,
        email=email,
        password_hash=hashed_password,
        phone=user_data.phone
    )

    try:
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role="CUSTOMER"))
        db.commit()
        db.refresh(user)

    except IntegrityError:
        db.rollback()
        raise ValueError("An account with this email already exists")

    except Exception:
        db.rollback()
        raise

    return user
from sqlalchemy.orm import Session

from app.models.user import User
from app.core.security import verify_password


def authenticate_user(
    db: Session,
    email: str,
    password: str
) -> User | None:

    normalized_email = email.strip().lower()

    user = db.query(User).filter(
        User.email == normalized_email
    ).first()

    if user is None:
        return None

    if not verify_password(password, user.password_hash):
        return None

    if not user.is_active:
        return None

    return user
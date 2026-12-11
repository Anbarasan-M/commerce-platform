from sqlalchemy.orm import Session

from app.models.user import User
from app.core.security import hash_password, verify_password

_DUMMY_PASSWORD_HASH = hash_password("timing-mitigation-dummy-password")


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
        verify_password(password, _DUMMY_PASSWORD_HASH)
        return None

    if not verify_password(password, user.password_hash):
        return None

    if not user.is_active:
        return None

    return user
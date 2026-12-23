from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models.customer import Customer
from app.models.email_verification_token import EmailVerificationToken
from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.user import UserCreate, UserProfileUpdate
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


def update_user_profile(
    db: Session,
    *,
    user_id: UUID,
    data: UserProfileUpdate,
) -> User:
    """Update permitted User fields and synchronize linked marketplace Customer atomically.

    Lock order: User -> Customer (matches R5 identity hierarchy).
    Email changes reset User.is_verified = False so verification cannot be bypassed.
    """
    payload = data.model_dump(exclude_unset=True)
    if not payload:
        user = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
        if user is None:
            raise LookupError("User not found")
        return user

    try:
        user = db.execute(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise LookupError("User not found")

        customer = db.execute(
            select(Customer)
            .where(
                Customer.user_id == user.id,
                Customer.business_id.is_(None),
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()

        if "email" in payload and payload["email"] is not None:
            new_email = str(payload["email"]).strip().lower()
            if new_email != user.email.strip().lower():
                existing_user = db.execute(
                    select(User.id).where(
                        User.email == new_email,
                        User.id != user.id,
                    )
                ).scalar_one_or_none()
                if existing_user is not None:
                    raise ValueError("An account with this email already exists")

                if customer is not None:
                    existing_customer = db.execute(
                        select(Customer.id).where(
                            Customer.business_id.is_(None),
                            Customer.user_id.is_not(None),
                            Customer.email == new_email,
                            Customer.id != customer.id,
                        )
                    ).scalar_one_or_none()
                    if existing_customer is not None:
                        raise ValueError("An account with this email already exists")

                user.email = new_email
                user.is_verified = False
                if customer is not None:
                    customer.email = new_email

                # Invalidate pending email verification tokens issued for the previous email
                # (lock order: User -> Customer -> EmailVerificationToken id ASC).
                now = datetime.now(timezone.utc)
                stale_ver_tokens = db.execute(
                    select(EmailVerificationToken)
                    .where(
                        EmailVerificationToken.user_id == user.id,
                        EmailVerificationToken.consumed_at.is_(None),
                    )
                    .order_by(EmailVerificationToken.id.asc())
                    .execution_options(populate_existing=True)
                    .with_for_update()
                ).scalars().all()
                for tok in stale_ver_tokens:
                    tok.consumed_at = now

        if "first_name" in payload and payload["first_name"] is not None:
            cleaned_first = payload["first_name"].strip()
            if not cleaned_first:
                raise ValueError("First name cannot be blank")
            user.first_name = cleaned_first
            if customer is not None:
                customer.first_name = cleaned_first

        if "last_name" in payload:
            raw_last = payload["last_name"]
            cleaned_last = raw_last.strip() if isinstance(raw_last, str) else None
            if cleaned_last == "":
                cleaned_last = None
            user.last_name = cleaned_last
            if customer is not None:
                # Customer.last_name is NOT NULL in legacy schema; fall back to first_name when omitted.
                customer.last_name = cleaned_last or user.first_name

        if "phone" in payload:
            raw_phone = payload["phone"]
            cleaned_phone = raw_phone.strip() if isinstance(raw_phone, str) else None
            if cleaned_phone == "":
                cleaned_phone = None
            user.phone = cleaned_phone
            if customer is not None:
                customer.phone = cleaned_phone

        db.commit()
        db.refresh(user)
        return user
    except IntegrityError:
        db.rollback()
        raise ValueError("An account with this email already exists")
    except (LookupError, ValueError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
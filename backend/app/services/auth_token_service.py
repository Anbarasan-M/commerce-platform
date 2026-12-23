"""Authentication token lifecycle, password change, and password reset services.

Identity Lock Hierarchy (R5 / R6-3):
    User (id ASC) -> Customer (id ASC) -> RefreshToken (id ASC)
    -> PasswordResetToken (id ASC) -> EmailVerificationToken (id ASC)
    -> CustomerAddress (id ASC)

These tables are locked strictly in that order to avoid deadlocks and remain
disjoint from commerce/settlement locks (Order, SellerOrder, Payment, Refund,
Inventory, SellerSettlement, SellerLedgerEntry).
"""

from datetime import datetime, timedelta, timezone
import logging
from typing import Callable
import uuid
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.jwt import create_access_token
from app.core.security import (
    constant_time_hash_equal,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    validate_password_policy,
    verify_password,
)
from app.models.email_verification_token import EmailVerificationToken
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.notification_service import enqueue_notification_in_tx

logger = logging.getLogger(__name__)

# Clean integration hook for R6 transactional notification/email delivery.
# Arguments: (recipient_email: str, raw_reset_token: str, expires_at: datetime) -> None
PasswordResetDeliveryHook = Callable[[str, str, datetime], None]


class AuthenticationFailedError(ValueError):
    """Raised when credentials or tokens fail authentication (maps to HTTP 401)."""


class CrossUserTokenError(PermissionError):
    """Raised when a user attempts to revoke/use a token owned by another user (maps to HTTP 403)."""


class RefreshTokenReuseError(AuthenticationFailedError):
    """Raised when an already-revoked/rotated refresh token is replayed (family revoked)."""


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _default_password_reset_delivery_hook(
    recipient_email: str,
    raw_token: str,
    expires_at: datetime,
) -> None:
    """No-op delivery hook until R6 introduces transactional email/notification outbox."""
    del recipient_email, raw_token  # Never log recipient emails or raw reset tokens.
    logger.info(
        "Password reset token issued (email delivery deferred to R6)",
        extra={"expires_at": expires_at.isoformat()},
    )


def issue_refresh_token(
    db: Session,
    user: User,
    *,
    family_id: UUID | None = None,
    session_label: str | None = None,
    commit: bool = True,
) -> tuple[RefreshToken, str]:
    """Create and persist a hashed CSPRNG refresh token for the given user."""
    raw_token = generate_opaque_token()
    token_hash = hash_opaque_token(raw_token)
    expires_at = _now_utc() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    record = RefreshToken(
        user_id=user.id,
        family_id=family_id or uuid.uuid4(),
        token_hash=token_hash,
        session_label=session_label.strip()[:120] if session_label else None,
        expires_at=expires_at,
    )
    db.add(record)
    if commit:
        db.commit()
        db.refresh(record)
    else:
        db.flush()
    return record, raw_token


def _revoke_family(
    db: Session,
    family_id: UUID,
    *,
    now: datetime,
    reason: str,
) -> int:
    tokens = db.execute(
        select(RefreshToken)
        .where(
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .order_by(RefreshToken.id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()
    for row in tokens:
        row.revoked_at = now
        row.revoked_reason = reason
    return len(tokens)


def revoke_all_user_refresh_tokens(
    db: Session,
    user_id: UUID,
    *,
    now: datetime | None = None,
    reason: str = "logout_all",
) -> int:
    """Revoke all unrevoked refresh tokens belonging to a user (caller holds User lock & commits)."""
    ts = now or _now_utc()
    tokens = db.execute(
        select(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .order_by(RefreshToken.id.asc())
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalars().all()
    for row in tokens:
        row.revoked_at = ts
        row.revoked_reason = reason
    return len(tokens)


def rotate_refresh_token(
    db: Session,
    raw_token: str,
    *,
    session_label: str | None = None,
) -> dict:
    """Atomically rotate a refresh token with reuse detection revoking the entire family."""
    if not raw_token or not raw_token.strip():
        raise AuthenticationFailedError("Invalid or expired refresh token")

    candidate_hash = hash_opaque_token(raw_token.strip())

    # Scalar projection first (no lock) to discover owner so we can lock in canonical User -> RefreshToken order.
    projection = db.execute(
        select(
            RefreshToken.id,
            RefreshToken.user_id,
            RefreshToken.family_id,
        ).where(RefreshToken.token_hash == candidate_hash)
    ).first()
    if projection is None:
        raise AuthenticationFailedError("Invalid or expired refresh token")

    token_id, owner_id, family_id = projection
    now = _now_utc()

    try:
        user = db.execute(
            select(User)
            .where(User.id == owner_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise AuthenticationFailedError("User not found or inactive")

        record = db.execute(
            select(RefreshToken)
            .where(RefreshToken.id == token_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if record is None or not constant_time_hash_equal(record.token_hash, candidate_hash):
            raise AuthenticationFailedError("Invalid or expired refresh token")

        if record.revoked_at is not None:
            # Reuse of a revoked or already-rotated token: revoke the entire token family immediately.
            _revoke_family(db, family_id, now=now, reason="reuse_detected")
            db.commit()
            logger.warning(
                "Refresh token reuse detected; revoked token family",
                extra={"user_id": str(owner_id), "family_id": str(family_id)},
            )
            raise RefreshTokenReuseError("Refresh token reuse detected; session revoked")

        if _ensure_utc(record.expires_at) <= now:
            record.revoked_at = now
            record.revoked_reason = "expired"
            db.commit()
            raise AuthenticationFailedError("Invalid or expired refresh token")

        new_record, new_raw_token = issue_refresh_token(
            db,
            user,
            family_id=record.family_id,
            session_label=session_label or record.session_label,
            commit=False,
        )
        record.revoked_at = now
        record.revoked_reason = "rotated"
        record.replaced_by_id = new_record.id

        access_token = create_access_token(
            str(user.id),
            roles=user.role_names,
            token_version=user.token_version,
        )
        db.commit()
        return {
            "access_token": access_token,
            "refresh_token": new_raw_token,
            "token_type": "bearer",
            "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        }
    except (AuthenticationFailedError, RefreshTokenReuseError):
        raise
    except Exception:
        db.rollback()
        raise


def logout_session(
    db: Session,
    *,
    current_user_id: UUID,
    raw_refresh_token: str | None = None,
) -> None:
    """Revoke the current session's refresh token family and bump User.token_version.

    Bumping token_version immediately invalidates previously issued access tokens across all
    API containers without an unbounded token blacklist table. Other active refresh-token
    families belonging to the user are preserved so those sessions can refresh smoothly.
    """
    now = _now_utc()
    family_id_to_revoke: UUID | None = None

    if raw_refresh_token and raw_refresh_token.strip():
        candidate_hash = hash_opaque_token(raw_refresh_token.strip())
        projection = db.execute(
            select(
                RefreshToken.id,
                RefreshToken.user_id,
                RefreshToken.family_id,
            ).where(RefreshToken.token_hash == candidate_hash)
        ).first()
        if projection is not None:
            _, owner_id, fam_id = projection
            if owner_id != current_user_id:
                raise CrossUserTokenError("Cannot revoke another user's refresh token")
            family_id_to_revoke = fam_id

    try:
        user = db.execute(
            select(User)
            .where(User.id == current_user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None:
            raise AuthenticationFailedError("User not found or inactive")

        if family_id_to_revoke is not None:
            _revoke_family(db, family_id_to_revoke, now=now, reason="logout")

        user.token_version += 1
        db.commit()
    except (AuthenticationFailedError, CrossUserTokenError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def change_user_password(
    db: Session,
    *,
    user_id: UUID,
    current_password: str,
    new_password: str,
) -> None:
    """Change authenticated user password, revoke all refresh tokens, and invalidate access tokens."""
    validate_password_policy(new_password)
    now = _now_utc()

    try:
        user = db.execute(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise AuthenticationFailedError("User not found or inactive")

        if not verify_password(current_password, user.password_hash):
            raise AuthenticationFailedError("Current password is incorrect")

        if verify_password(new_password, user.password_hash):
            raise ValueError("New password must be different from your current password")

        user.password_hash = hash_password(new_password)
        user.password_changed_at = now
        user.token_version += 1
        revoke_all_user_refresh_tokens(db, user.id, now=now, reason="password_changed")
        db.commit()
        logger.info("User password changed", extra={"user_id": str(user.id)})
    except (AuthenticationFailedError, ValueError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def request_password_reset(
    db: Session,
    *,
    email: str,
    delivery_hook: PasswordResetDeliveryHook | None = None,
) -> None:
    """Create a single-use hashed password reset token if account exists and is active.

    Always returns None (caller returns generic message) to prevent user enumeration.
    Commits before invoking delivery_hook so no DB lock is held during external delivery.
    """
    normalized_email = email.strip().lower()
    user_id = db.execute(
        select(User.id).where(User.email == normalized_email, User.is_active.is_(True))
    ).scalar_one_or_none()

    if user_id is None:
        return

    now = _now_utc()
    raw_token = generate_opaque_token()
    token_hash = hash_opaque_token(raw_token)
    expires_at = now + timedelta(minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)
    recipient_email: str | None = None

    try:
        user = db.execute(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            db.rollback()
            return

        # Invalidate any previously issued unconsumed reset tokens for this user.
        prior_tokens = db.execute(
            select(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.consumed_at.is_(None),
            )
            .order_by(PasswordResetToken.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()
        for prior in prior_tokens:
            prior.consumed_at = now

        reset_record = PasswordResetToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        db.add(reset_record)
        db.flush()

        # Default path (R6-3): enqueue encrypted notification inside the exact same transaction
        # so a failed DB write leaves neither a usable reset token nor a notification outbox row.
        if delivery_hook is None:
            enqueue_notification_in_tx(
                db,
                idempotency_key=f"password_reset:{reset_record.id}",
                event_type="customer.password_reset",
                template_key="customer.password_reset",
                recipient_user_id=user.id,
                recipient_address=user.email,
                entity_type="password_reset_token",
                entity_id=reset_record.id,
                payload={"expires_at": expires_at.isoformat()},
                secret_payload={"token": raw_token},
            )

        recipient_email = user.email
        db.commit()
    except Exception:
        db.rollback()
        raise

    if delivery_hook is not None:
        delivery_hook(recipient_email, raw_token, expires_at)


def confirm_password_reset(
    db: Session,
    *,
    raw_token: str,
    new_password: str,
) -> None:
    """Atomically verify & consume a reset token, update password, and revoke active sessions."""
    validate_password_policy(new_password)
    if not raw_token or not raw_token.strip():
        raise ValueError("Invalid or expired password reset token")

    candidate_hash = hash_opaque_token(raw_token.strip())
    projection = db.execute(
        select(PasswordResetToken.id, PasswordResetToken.user_id).where(
            PasswordResetToken.token_hash == candidate_hash
        )
    ).first()
    if projection is None:
        raise ValueError("Invalid or expired password reset token")

    reset_id, owner_id = projection
    now = _now_utc()

    try:
        # Canonical identity lock order (R6-3 fix):
        #   User -> RefreshToken (id ASC) -> PasswordResetToken (id ASC)
        # Pre-lock RefreshTokens BEFORE PasswordResetTokens without mutating them,
        # so an invalid/expired/reused reset token rolls back cleanly with zero side effects.
        user = db.execute(
            select(User)
            .where(User.id == owner_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise ValueError("Invalid or expired password reset token")

        active_refresh_tokens = db.execute(
            select(RefreshToken)
            .where(
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
            )
            .order_by(RefreshToken.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        unconsumed_reset_tokens = db.execute(
            select(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.consumed_at.is_(None),
            )
            .order_by(PasswordResetToken.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        reset_record = next((r for r in unconsumed_reset_tokens if r.id == reset_id), None)
        if (
            reset_record is None
            or not constant_time_hash_equal(reset_record.token_hash, candidate_hash)
            or reset_record.consumed_at is not None
            or _ensure_utc(reset_record.expires_at) <= now
        ):
            raise ValueError("Invalid or expired password reset token")

        user.password_hash = hash_password(new_password)
        user.password_changed_at = now
        user.token_version += 1

        for row in unconsumed_reset_tokens:
            row.consumed_at = now

        for rt in active_refresh_tokens:
            rt.revoked_at = now
            rt.revoked_reason = "password_reset"

        db.commit()
        logger.info("Password reset completed", extra={"user_id": str(user.id)})
    except ValueError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def request_email_verification(
    db: Session,
    *,
    user_id: UUID,
) -> bool:
    """Issue a single-use hashed email verification token and enqueue encrypted delivery in-tx.

    Returns True when a new verification notification was enqueued; False when already verified.
    Never marks the user verified upon issuance or delivery.
    Lock order: User -> EmailVerificationToken (id ASC).
    """
    now = _now_utc()
    raw_token = generate_opaque_token()
    token_hash = hash_opaque_token(raw_token)
    expires_at = now + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS)

    try:
        user = db.execute(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise AuthenticationFailedError("User not found or inactive")

        if user.is_verified:
            db.rollback()
            return False

        # Invalidate any previously issued unconsumed verification tokens so active rows stay bounded.
        prior_tokens = db.execute(
            select(EmailVerificationToken)
            .where(
                EmailVerificationToken.user_id == user.id,
                EmailVerificationToken.consumed_at.is_(None),
            )
            .order_by(EmailVerificationToken.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()
        for prior in prior_tokens:
            prior.consumed_at = now

        record = EmailVerificationToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        db.add(record)
        db.flush()

        enqueue_notification_in_tx(
            db,
            idempotency_key=f"email_verification:{record.id}",
            event_type="customer.email_verification",
            template_key="customer.email_verification",
            recipient_user_id=user.id,
            recipient_address=user.email,
            entity_type="email_verification_token",
            entity_id=record.id,
            payload={
                "first_name": user.first_name,
                "expires_at": expires_at.isoformat(),
            },
            secret_payload={"token": raw_token},
        )
        db.commit()
        logger.info("Email verification requested", extra={"user_id": str(user.id)})
        return True
    except AuthenticationFailedError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def confirm_email_verification(
    db: Session,
    *,
    raw_token: str,
) -> None:
    """Atomically verify & consume a verification token and mark User.is_verified = True.

    Does NOT bump token_version or revoke existing sessions.
    Lock order: User -> EmailVerificationToken (id ASC).
    """
    if not raw_token or not raw_token.strip():
        raise ValueError("Invalid or expired email verification token")

    candidate_hash = hash_opaque_token(raw_token.strip())
    projection = db.execute(
        select(EmailVerificationToken.id, EmailVerificationToken.user_id).where(
            EmailVerificationToken.token_hash == candidate_hash
        )
    ).first()
    if projection is None:
        raise ValueError("Invalid or expired email verification token")

    ver_id, owner_id = projection
    now = _now_utc()

    try:
        user = db.execute(
            select(User)
            .where(User.id == owner_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            raise ValueError("Invalid or expired email verification token")

        unconsumed_tokens = db.execute(
            select(EmailVerificationToken)
            .where(
                EmailVerificationToken.user_id == user.id,
                EmailVerificationToken.consumed_at.is_(None),
            )
            .order_by(EmailVerificationToken.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        target = next((r for r in unconsumed_tokens if r.id == ver_id), None)
        if (
            target is None
            or not constant_time_hash_equal(target.token_hash, candidate_hash)
            or target.consumed_at is not None
            or _ensure_utc(target.expires_at) <= now
        ):
            raise ValueError("Invalid or expired email verification token")

        user.is_verified = True
        for row in unconsumed_tokens:
            row.consumed_at = now

        db.commit()
        logger.info("Email verification completed", extra={"user_id": str(user.id)})
    except ValueError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

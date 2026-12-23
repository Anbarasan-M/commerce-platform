from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import logging
import re
from urllib.parse import unquote
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.notification_crypto import decrypt_secret_payload
from app.core.rate_limit import reset_rate_limiters
from app.core.security import hash_opaque_token, hash_password
from app.models.email_verification_token import EmailVerificationToken
from app.models.notification_outbox import NotificationOutbox
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_role import UserRole
from app.services.auth_token_service import (
    confirm_email_verification,
    confirm_password_reset,
    request_email_verification,
    request_password_reset,
)
from app.services.email_provider import InMemoryEmailProvider
from app.services.notification_worker import process_pending_notifications
from tests.pg_isolation import _BACKEND_DIR, ephemeral_pg_session_factory


def _make_user(
    db: Session,
    *,
    email: str | None = None,
    password: str = "StrongPassword123!",
    is_verified: bool = False,
) -> User:
    u = User(
        first_name="Identity",
        last_name="Tester",
        email=(email or f"r63-{uuid.uuid4().hex[:8]}@example.com").lower(),
        password_hash=hash_password(password),
        is_active=True,
        is_verified=is_verified,
    )
    db.add(u)
    db.flush()
    db.add(UserRole(user_id=u.id, role="CUSTOMER"))
    db.commit()
    db.refresh(u)
    return u


def _extract_token_from_email(text_body: str) -> str:
    match = re.search(r"token=([^\s&]+)", text_body)
    assert match is not None, f"Token link not found in email body: {text_body}"
    return unquote(match.group(1))


def test_password_reset_enqueues_encrypted_notification_and_works_e2e(
    client: TestClient, db_session: Session, caplog
):
    user = _make_user(db_session, password="OldPassword123!")
    login_resp = client.post(
        "/auth/login", json={"email": user.email, "password": "OldPassword123!"}
    )
    assert login_resp.status_code == 200
    old_tokens = login_resp.json()

    with caplog.at_level(logging.INFO):
        req_resp = client.post(
            "/auth/password-reset/request", json={"email": user.email}
        )
    assert req_resp.status_code == 200
    assert "token" not in req_resp.json()

    reset_row = db_session.query(PasswordResetToken).filter_by(user_id=user.id).one()
    notif = (
        db_session.query(NotificationOutbox)
        .filter_by(idempotency_key=f"password_reset:{reset_row.id}")
        .one()
    )
    assert notif.event_type == "customer.password_reset"
    assert notif.template_key == "customer.password_reset"
    assert notif.recipient_address == user.email
    assert notif.encrypted_secret_payload is not None

    raw_token = decrypt_secret_payload(notif.encrypted_secret_payload)["token"]
    # Raw token must NEVER appear in plaintext payload, encrypted column, hash column, API response, or logs
    assert raw_token not in str(notif.payload)
    assert raw_token not in notif.encrypted_secret_payload
    assert raw_token != reset_row.token_hash
    assert reset_row.token_hash == hash_opaque_token(raw_token)
    assert raw_token not in req_resp.text
    assert raw_token not in caplog.text

    # Worker delivers notification and wipes ciphertext
    provider = InMemoryEmailProvider()
    counts = process_pending_notifications(
        db_session, provider=provider, lease_renew_interval_seconds=None
    )
    assert counts["sent"] == 1
    db_session.refresh(notif)
    assert notif.encrypted_secret_payload is None
    emailed_token = _extract_token_from_email(provider.sent_messages[0].text_body)
    assert emailed_token == raw_token

    # Invalid reset token does NOT revoke existing active sessions!
    bad = client.post(
        "/auth/password-reset/confirm",
        json={"token": "invalid-reset-token", "new_password": "NewPassword456!"},
    )
    assert bad.status_code == 400
    assert (
        client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {old_tokens['access_token']}"},
        ).status_code
        == 200
    )

    # Confirm valid reset -> revokes old access & refresh tokens
    ok = client.post(
        "/auth/password-reset/confirm",
        json={"token": emailed_token, "new_password": "NewPassword456!"},
    )
    assert ok.status_code == 200
    assert (
        client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {old_tokens['access_token']}"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/refresh", json={"refresh_token": old_tokens["refresh_token"]}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/auth/login", json={"email": user.email, "password": "NewPassword456!"}
        ).status_code
        == 200
    )


def test_email_verification_e2e_preserves_sessions_and_handles_edge_cases(
    client: TestClient, db_session: Session, monkeypatch
):
    user = _make_user(db_session, is_verified=False)
    login = client.post(
        "/auth/login", json={"email": user.email, "password": "StrongPassword123!"}
    ).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}

    # Request twice -> only one unconsumed verification token remains active
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    active_tokens = (
        db_session.query(EmailVerificationToken)
        .filter(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.consumed_at.is_(None),
        )
        .all()
    )
    assert len(active_tokens) == 1
    latest_token_row = active_tokens[0]

    # Issuing & delivering MUST NOT mark user verified
    provider = InMemoryEmailProvider()
    counts = process_pending_notifications(
        db_session, provider=provider, lease_renew_interval_seconds=None
    )
    assert counts["sent"] == 2
    db_session.refresh(user)
    assert user.is_verified is False

    latest_notif = (
        db_session.query(NotificationOutbox)
        .filter_by(idempotency_key=f"email_verification:{latest_token_row.id}")
        .one()
    )
    assert latest_notif.encrypted_secret_payload is None

    # Find emailed token matching the latest active hash
    matched_raw = None
    for msg in provider.sent_messages:
        candidate = _extract_token_from_email(msg.text_body)
        if hash_opaque_token(candidate) == latest_token_row.token_hash:
            matched_raw = candidate
            break
    assert matched_raw is not None

    # Confirm verifies user WITHOUT invalidating existing access or refresh tokens!
    confirm_resp = client.post(
        "/auth/email-verification/confirm", json={"token": matched_raw}
    )
    assert confirm_resp.status_code == 200
    db_session.refresh(user)
    assert user.is_verified is True
    assert client.get("/auth/me", headers=headers).status_code == 200
    assert (
        client.post(
            "/auth/refresh", json={"refresh_token": login["refresh_token"]}
        ).status_code
        == 200
    )

    # Reused token rejected
    assert (
        client.post(
            "/auth/email-verification/confirm", json={"token": matched_raw}
        ).status_code
        == 400
    )

    # Already-verified user receives safe response and NO new token/notification
    count_before = db_session.query(NotificationOutbox).count()
    already_resp = client.post("/auth/email-verification/request", headers=headers)
    assert already_resp.status_code == 200
    assert db_session.query(NotificationOutbox).count() == count_before

    # Expired token rejected
    u2 = _make_user(db_session, is_verified=False)
    request_email_verification(db_session, user_id=u2.id)
    ver_row = db_session.query(EmailVerificationToken).filter_by(user_id=u2.id).one()
    n2 = (
        db_session.query(NotificationOutbox)
        .filter_by(idempotency_key=f"email_verification:{ver_row.id}")
        .one()
    )
    raw2 = decrypt_secret_payload(n2.encrypted_secret_payload)["token"]
    ver_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    assert (
        client.post(
            "/auth/email-verification/confirm", json={"token": raw2}
        ).status_code
        == 400
    )
    db_session.refresh(u2)
    assert u2.is_verified is False

    # Email change invalidates pending verification token
    u3 = _make_user(db_session, is_verified=False)
    u3_login = client.post(
        "/auth/login", json={"email": u3.email, "password": "StrongPassword123!"}
    ).json()
    u3_headers = {"Authorization": f"Bearer {u3_login['access_token']}"}
    request_email_verification(db_session, user_id=u3.id)
    ver3 = db_session.query(EmailVerificationToken).filter_by(user_id=u3.id).one()
    n3 = (
        db_session.query(NotificationOutbox)
        .filter_by(idempotency_key=f"email_verification:{ver3.id}")
        .one()
    )
    raw3 = decrypt_secret_payload(n3.encrypted_secret_payload)["token"]
    assert (
        client.patch(
            "/auth/me", headers=u3_headers, json={"email": f"new-{u3.email}"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/auth/email-verification/confirm", json={"token": raw3}
        ).status_code
        == 400
    )

    # Rate limiting check
    reset_rate_limiters()
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    try:
        assert client.post("/auth/email-verification/request", headers=u3_headers).status_code == 200
        assert client.post("/auth/email-verification/request", headers=u3_headers).status_code == 200
        limited = client.post("/auth/email-verification/request", headers=u3_headers)
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers
    finally:
        reset_rate_limiters()


def test_rollback_when_encryption_fails_leaves_no_token_or_notification(
    db_session: Session, monkeypatch
):
    user = _make_user(db_session, is_verified=False)
    monkeypatch.setattr(settings, "NOTIFICATION_ENCRYPTION_KEY", "")

    try:
        request_password_reset(db_session, email=user.email)
        raise AssertionError("Expected encryption error")
    except RuntimeError:
        pass
    assert db_session.query(PasswordResetToken).filter_by(user_id=user.id).count() == 0
    assert db_session.query(NotificationOutbox).count() == 0

    try:
        request_email_verification(db_session, user_id=user.id)
        raise AssertionError("Expected encryption error")
    except RuntimeError:
        pass
    assert db_session.query(EmailVerificationToken).filter_by(user_id=user.id).count() == 0
    assert db_session.query(NotificationOutbox).count() == 0


def test_postgres_concurrent_email_verification_reset_and_migration():
    with ephemeral_pg_session_factory() as (pg_engine, pg_factory):
        with pg_factory() as seed:
            user = _make_user(seed, email="pg.r63@example.com", is_verified=False)
            assert request_email_verification(seed, user_id=user.id) is True
            ver_row = (
                seed.query(EmailVerificationToken).filter_by(user_id=user.id).one()
            )
            ver_notif = (
                seed.query(NotificationOutbox)
                .filter_by(idempotency_key=f"email_verification:{ver_row.id}")
                .one()
            )
            raw_ver_token = decrypt_secret_payload(ver_notif.encrypted_secret_payload)[
                "token"
            ]

            request_password_reset(seed, email=user.email)
            reset_row = seed.query(PasswordResetToken).filter_by(user_id=user.id).one()
            reset_notif = (
                seed.query(NotificationOutbox)
                .filter_by(idempotency_key=f"password_reset:{reset_row.id}")
                .one()
            )
            raw_reset_token = decrypt_secret_payload(
                reset_notif.encrypted_secret_payload
            )["token"]
            user_id = user.id

            seed.add(
                RefreshToken(
                    user_id=user.id,
                    family_id=uuid.uuid4(),
                    token_hash=hash_opaque_token(f"rt-{uuid.uuid4().hex}"),
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                )
            )
            seed.commit()

        # Concurrent email verification: exactly 1 succeeds, 1 rejected
        def _do_verify(_):
            with pg_factory() as s:
                try:
                    confirm_email_verification(s, raw_token=raw_ver_token)
                    return "ok"
                except ValueError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            ver_results = list(pool.map(_do_verify, range(2)))
        assert sorted(ver_results) == ["ok", "rejected"], ver_results

        # Concurrent password reset (fixed canonical lock order User -> RefreshToken -> PasswordResetToken)
        def _do_reset(_):
            with pg_factory() as s:
                try:
                    confirm_password_reset(
                        s, raw_token=raw_reset_token, new_password="PgResetNewPassword1!"
                    )
                    return "ok"
                except ValueError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            reset_results = list(pool.map(_do_reset, range(2)))
        assert sorted(reset_results) == ["ok", "rejected"], reset_results

        with pg_factory() as check_s:
            u = check_s.get(User, user_id)
            assert u.is_verified is True
            assert (
                check_s.query(RefreshToken)
                .filter(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
                .count()
                == 0
            )

        # Migration downgrade -> t7c8d9e0f1a2 and re-upgrade -> u8d9e0f1a2b3
        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = pg_engine.url.render_as_string(hide_password=False)
            alembic_cfg = AlembicConfig()
            alembic_cfg.set_main_option("path_separator", "os")
            alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
            alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))

            command.downgrade(alembic_cfg, "t7c8d9e0f1a2")
            command.upgrade(alembic_cfg, "head")
            with pg_engine.connect() as conn:
                assert (
                    conn.execute(
                        text("SELECT count(*) FROM email_verification_tokens")
                    ).scalar()
                    == 0
                )
        finally:
            settings.DATABASE_URL = orig_url

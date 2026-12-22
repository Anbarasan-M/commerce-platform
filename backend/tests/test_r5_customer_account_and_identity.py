from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.jwt import create_access_token, decode_access_token
from app.core.rate_limit import reset_rate_limiters
from app.core.security import hash_opaque_token, hash_password, verify_password
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.customer_address import CustomerAddress
from app.models.order import Order
from app.models.password_reset_token import PasswordResetToken
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_role import UserRole
from app.services.auth_token_service import (
    RefreshTokenReuseError,
    confirm_password_reset,
    issue_refresh_token,
    request_password_reset,
    rotate_refresh_token,
)
from app.services.customer_address_service import set_default_shipping_address
from app.services.marketplace_order_service import claim_guest_orders
from tests.pg_isolation import _BACKEND_DIR, ephemeral_pg_session_factory


def _make_role_user(
    db_session: Session,
    *,
    email: str | None = None,
    password: str = "StrongPassword123!",
    role: str = "CUSTOMER",
    is_verified: bool = False,
    first_name: str = "Test",
    last_name: str | None = "User",
    phone: str | None = "+919876543210",
) -> User:
    user = User(
        first_name=first_name,
        last_name=last_name,
        email=(email or f"r5-{uuid.uuid4().hex[:8]}@example.com").lower(),
        password_hash=hash_password(password),
        phone=phone,
        is_active=True,
        is_verified=is_verified,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserRole(user_id=user.id, role=role))
    db_session.commit()
    db_session.refresh(user)
    return user


def _make_customer_profile(db_session: Session, user: User) -> Customer:
    customer = Customer(
        business_id=None,
        user_id=user.id,
        first_name=user.first_name,
        last_name=user.last_name or user.first_name,
        email=user.email,
        phone=user.phone,
        status="active",
    )
    db_session.add(customer)
    db_session.commit()
    db_session.refresh(customer)
    return customer


def _make_order(
    db_session: Session,
    *,
    customer_email: str,
    customer_id=None,
    business_id=None,
    store_id=None,
    order_number: str | None = None,
    shipping_address: dict | None = None,
) -> Order:
    cart = Cart(
        session_id=uuid.uuid4(),
        business_id=business_id,
        store_id=store_id,
        customer_id=customer_id,
        currency="INR",
        status="converted",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    db_session.add(cart)
    db_session.flush()

    order = Order(
        order_number=order_number or f"ORD-{uuid.uuid4().hex[:8].upper()}",
        business_id=business_id,
        store_id=store_id,
        cart_id=cart.id,
        customer_id=customer_id,
        customer_name="Guest Buyer",
        customer_email=customer_email.strip().lower(),
        customer_phone="+919876543210",
        shipping_address=shipping_address
        or {
            "address_line_1": "12 MG Road",
            "city": "Bengaluru",
            "state": "Karnataka",
            "postal_code": "560001",
            "country_code": "IN",
        },
        currency="INR",
        subtotal=Decimal("1000.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("1000.00"),
        status="pending",
        payment_status="unpaid",
        refund_status="none",
    )
    db_session.add(order)
    db_session.commit()
    db_session.refresh(order)
    return order


def _login(client: TestClient, email: str, password: str, session_label: str | None = None) -> dict:
    payload = {"email": email, "password": password}
    if session_label:
        payload["session_label"] = session_label
    resp = client.post("/auth/login", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 1. Password Change & Access-Token Revocation
# ---------------------------------------------------------------------------


def test_change_password_success_revokes_tokens_and_invalidates_access(
    client: TestClient, db_session: Session
):
    user = _make_role_user(db_session, password="OldPassword123!")
    tokens = _login(client, user.email, "OldPassword123!")
    access_headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    resp = client.post(
        "/auth/change-password",
        headers=access_headers,
        json={
            "current_password": "OldPassword123!",
            "new_password": "NewPassword456!",
        },
    )
    assert resp.status_code == 200

    # Old access token must be rejected immediately via token_version bump.
    assert client.get("/auth/me", headers=access_headers).status_code == 401
    # Old refresh token must be revoked.
    assert (
        client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code
        == 401
    )
    # Old password fails, new password succeeds.
    assert (
        client.post(
            "/auth/login",
            json={"email": user.email, "password": "OldPassword123!"},
        ).status_code
        == 401
    )
    new_tokens = _login(client, user.email, "NewPassword456!")
    assert (
        client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {new_tokens['access_token']}"},
        ).status_code
        == 200
    )


def test_change_password_validation_errors(client: TestClient, db_session: Session):
    user = _make_role_user(db_session, password="OldPassword123!")
    tokens = _login(client, user.email, "OldPassword123!")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # Wrong current password
    wrong = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": "WrongPassword99!", "new_password": "NewPassword456!"},
    )
    assert wrong.status_code == 401

    # Weak new password (missing special char)
    weak = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": "OldPassword123!", "new_password": "Password1234"},
    )
    assert weak.status_code == 400

    # Reusing current password
    reused = client.post(
        "/auth/change-password",
        headers=headers,
        json={"current_password": "OldPassword123!", "new_password": "OldPassword123!"},
    )
    assert reused.status_code == 400

    # Existing access token remains valid after failed attempts
    assert client.get("/auth/me", headers=headers).status_code == 200


# ---------------------------------------------------------------------------
# 2. Password Reset Workflow
# ---------------------------------------------------------------------------


def test_password_reset_request_generic_and_hashes_token(client: TestClient, db_session: Session):
    user = _make_role_user(db_session, email="reset.user@example.com")

    known = client.post("/auth/password-reset/request", json={"email": user.email})
    unknown = client.post("/auth/password-reset/request", json={"email": "nobody@example.com"})

    assert known.status_code == 200
    assert unknown.status_code == 200
    assert known.json() == unknown.json()
    assert "token" not in known.json()

    rows = db_session.query(PasswordResetToken).filter_by(user_id=user.id).all()
    assert len(rows) == 1
    assert len(rows[0].token_hash) == 64


def test_password_reset_lifecycle_and_revocation(client: TestClient, db_session: Session):
    user = _make_role_user(db_session, password="OldPassword123!")
    login_tokens = _login(client, user.email, "OldPassword123!")
    old_headers = {"Authorization": f"Bearer {login_tokens['access_token']}"}

    captured: list[tuple[str, str, datetime]] = []

    def _capture(email: str, raw_token: str, expires_at: datetime) -> None:
        captured.append((email, raw_token, expires_at))

    request_password_reset(db_session, email=user.email, delivery_hook=_capture)
    assert len(captured) == 1
    _, raw_token, _ = captured[0]

    # DB stores only hash, never plaintext token.
    row = db_session.query(PasswordResetToken).filter_by(user_id=user.id).one()
    assert row.token_hash == hash_opaque_token(raw_token)
    assert row.token_hash != raw_token

    # Invalid token rejected.
    bad = client.post(
        "/auth/password-reset/confirm",
        json={"token": "not-a-valid-token", "new_password": "ResetPassword456!"},
    )
    assert bad.status_code == 400

    # Valid reset succeeds.
    ok = client.post(
        "/auth/password-reset/confirm",
        json={"token": raw_token, "new_password": "ResetPassword456!"},
    )
    assert ok.status_code == 200

    # Reused token rejected.
    replay = client.post(
        "/auth/password-reset/confirm",
        json={"token": raw_token, "new_password": "AnotherPassword789!"},
    )
    assert replay.status_code == 400

    # Existing access and refresh tokens invalidated.
    assert client.get("/auth/me", headers=old_headers).status_code == 401
    assert (
        client.post(
            "/auth/refresh", json={"refresh_token": login_tokens["refresh_token"]}
        ).status_code
        == 401
    )

    # New password works.
    _login(client, user.email, "ResetPassword456!")


def test_password_reset_expired_token_and_rate_limit(
    client: TestClient, db_session: Session, monkeypatch
):
    user = _make_role_user(db_session, password="OldPassword123!")
    captured: list[str] = []
    request_password_reset(
        db_session,
        email=user.email,
        delivery_hook=lambda _e, tok, _exp: captured.append(tok),
    )
    raw_token = captured[0]

    row = db_session.query(PasswordResetToken).filter_by(user_id=user.id).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    exp_resp = client.post(
        "/auth/password-reset/confirm",
        json={"token": raw_token, "new_password": "NewPassword456!"},
    )
    assert exp_resp.status_code == 400

    # Rate limit enforcement
    reset_rate_limiters()
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    try:
        assert client.post("/auth/password-reset/request", json={"email": user.email}).status_code == 200
        assert client.post("/auth/password-reset/request", json={"email": user.email}).status_code == 200
        limited = client.post("/auth/password-reset/request", json={"email": user.email})
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers
    finally:
        reset_rate_limiters()


# ---------------------------------------------------------------------------
# 3. Refresh Tokens, Reuse Detection, Logout & Optional JWT Claims
# ---------------------------------------------------------------------------


def test_refresh_rotation_reuse_detection_and_multi_session_logout(
    client: TestClient, db_session: Session
):
    user = _make_role_user(db_session, role="CUSTOMER")
    other_user = _make_role_user(db_session, role="CUSTOMER")

    session_a = _login(client, user.email, "StrongPassword123!", session_label="web")
    session_b = _login(client, user.email, "StrongPassword123!", session_label="mobile")
    other_session = _login(client, other_user.email, "StrongPassword123!")

    # Cross-user logout cannot revoke another user's token.
    cross = client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {session_a['access_token']}"},
        json={"refresh_token": other_session["refresh_token"]},
    )
    assert cross.status_code == 403
    assert (
        client.post(
            "/auth/refresh", json={"refresh_token": other_session["refresh_token"]}
        ).status_code
        == 200
    )

    # Rotate session A -> A2
    rot_a = client.post("/auth/refresh", json={"refresh_token": session_a["refresh_token"]})
    assert rot_a.status_code == 200
    session_a2 = rot_a.json()
    assert session_a2["refresh_token"] != session_a["refresh_token"]

    # Role claims preserved in rotated access token
    decoded = decode_access_token(session_a2["access_token"])
    assert decoded is not None
    assert "CUSTOMER" in decoded["roles"]

    # Logout session B: revokes family B and bumps token_version (invalidating existing access tokens).
    out = client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {session_b['access_token']}"},
        json={"refresh_token": session_b["refresh_token"]},
    )
    assert out.status_code == 200
    assert (
        client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {session_b['access_token']}"},
        ).status_code
        == 401
    )
    assert (
        client.post("/auth/refresh", json={"refresh_token": session_b["refresh_token"]}).status_code
        == 401
    )

    # Session A2 is a different family -> can still refresh and receive a valid new access token!
    rot_a2 = client.post("/auth/refresh", json={"refresh_token": session_a2["refresh_token"]})
    assert rot_a2.status_code == 200
    session_a3 = rot_a2.json()
    assert (
        client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {session_a3['access_token']}"},
        ).status_code
        == 200
    )

    # Reuse detection: replaying already-rotated session_a token revokes the entire family A (including A3!).
    reuse = client.post("/auth/refresh", json={"refresh_token": session_a["refresh_token"]})
    assert reuse.status_code == 401
    assert (
        client.post("/auth/refresh", json={"refresh_token": session_a3["refresh_token"]}).status_code
        == 401
    )


def test_refresh_expired_token_rejected(client: TestClient, db_session: Session):
    user = _make_role_user(db_session)
    record, raw_token = issue_refresh_token(db_session, user)
    record.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    db_session.commit()

    resp = client.post("/auth/refresh", json={"refresh_token": raw_token})
    assert resp.status_code == 401


def test_jwt_issuer_and_audience_enforced_when_configured(monkeypatch, db_session: Session):
    user = _make_role_user(db_session)
    monkeypatch.setattr(settings, "JWT_ISSUER", "commerce-test-issuer")
    monkeypatch.setattr(settings, "JWT_AUDIENCE", "commerce-test-aud")

    tok = create_access_token(str(user.id), roles=["CUSTOMER"], token_version=user.token_version)
    decoded = decode_access_token(tok)
    assert decoded is not None
    assert decoded["iss"] == "commerce-test-issuer"
    assert decoded["aud"] == "commerce-test-aud"

    monkeypatch.setattr(settings, "JWT_AUDIENCE", "different-audience")
    assert decode_access_token(tok) is None


# ---------------------------------------------------------------------------
# 4. Profile Synchronization
# ---------------------------------------------------------------------------


def test_profile_update_syncs_user_and_customer_and_blocks_protected_fields(
    client: TestClient, db_session: Session
):
    user = _make_role_user(db_session, email="sync@example.com", is_verified=True)
    other = _make_role_user(db_session, email="taken.sync@example.com")
    customer = _make_customer_profile(db_session, user)
    tokens = _login(client, user.email, "StrongPassword123!")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # Protected fields rejected via extra="forbid"
    for forbidden in (
        {"roles": ["MARKETPLACE_ADMIN"]},
        {"role": "MARKETPLACE_ADMIN"},
        {"is_verified": True},
        {"is_active": False},
        {"token_version": 99},
    ):
        assert client.patch("/auth/me", headers=headers, json=forbidden).status_code == 422

    # Duplicate email rejected
    dup = client.patch("/auth/me", headers=headers, json={"email": other.email})
    assert dup.status_code == 409

    # Valid update including email change resets is_verified=False and syncs Customer
    upd = client.patch(
        "/auth/me",
        headers=headers,
        json={
            "first_name": "Asha",
            "last_name": "Rao",
            "phone": "+919111122222",
            "email": "Asha.New@Example.com",
        },
    )
    assert upd.status_code == 200
    body = upd.json()
    assert body["first_name"] == "Asha"
    assert body["last_name"] == "Rao"
    assert body["phone"] == "+919111122222"
    assert body["email"] == "asha.new@example.com"
    assert body["is_verified"] is False

    db_session.refresh(customer)
    assert customer.first_name == "Asha"
    assert customer.last_name == "Rao"
    assert customer.phone == "+919111122222"
    assert customer.email == "asha.new@example.com"

    # Reverse direction: PATCH /marketplace/customers/me syncs back to User
    cust_upd = client.patch(
        "/marketplace/customers/me",
        headers=headers,
        json={"first_name": "Asha2", "last_name": "Rao2", "phone": "+919333344444"},
    )
    assert cust_upd.status_code == 200
    db_session.refresh(user)
    assert user.first_name == "Asha2"
    assert user.last_name == "Rao2"
    assert user.phone == "+919333344444"


def test_profile_update_seller_and_admin_without_customer_row(
    client: TestClient, db_session: Session
):
    admin = _make_role_user(db_session, role="MARKETPLACE_ADMIN", email="admin.prof@example.com")
    tokens = _login(client, admin.email, "StrongPassword123!")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    resp = client.patch("/auth/me", headers=headers, json={"first_name": "PlatformAdmin"})
    assert resp.status_code == 200
    assert resp.json()["first_name"] == "PlatformAdmin"
    assert "MARKETPLACE_ADMIN" in resp.json()["roles"]


# ---------------------------------------------------------------------------
# 5. Guest Order Claiming
# ---------------------------------------------------------------------------


def test_guest_order_claiming_rules(
    client: TestClient, db_session: Session, create_business_with_membership, create_store
):
    verified_user = _make_role_user(
        db_session, email="buyer@example.com", is_verified=True
    )
    unverified_user = _make_role_user(
        db_session, email="buyer.unv@example.com", is_verified=False
    )
    other_user = _make_role_user(
        db_session, email="other.buyer@example.com", is_verified=True
    )
    other_customer = _make_customer_profile(db_session, other_user)

    biz, _ = create_business_with_membership(user=other_user)
    store = create_store(business=biz)

    guest_order_1 = _make_order(db_session, customer_email="buyer@example.com")
    guest_order_2 = _make_order(db_session, customer_email="BUYER@example.com")
    wrong_email_order = _make_order(db_session, customer_email="someone.else@example.com")
    already_registered = _make_order(
        db_session, customer_email="buyer@example.com", customer_id=other_customer.id
    )
    legacy_order = _make_order(
        db_session,
        customer_email="buyer@example.com",
        business_id=biz.id,
        store_id=store.id,
    )

    unv_headers = {"Authorization": f"Bearer {_login(client, unverified_user.email, 'StrongPassword123!')['access_token']}"}
    v_headers = {"Authorization": f"Bearer {_login(client, verified_user.email, 'StrongPassword123!')['access_token']}"}
    other_headers = {"Authorization": f"Bearer {_login(client, other_user.email, 'StrongPassword123!')['access_token']}"}

    # Unverified email rejected
    assert (
        client.post(
            "/marketplace/orders/guest/claim",
            headers=unv_headers,
            json={"order_number": guest_order_1.order_number},
        ).status_code
        == 403
    )

    # Batch claim mixes eligible and ineligible safely
    resp = client.post(
        "/marketplace/orders/guest/claim",
        headers=v_headers,
        json={
            "order_numbers": [
                guest_order_1.order_number,
                guest_order_2.order_number,
                wrong_email_order.order_number,
                already_registered.order_number,
                legacy_order.order_number,
            ]
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert {o["order_number"] for o in data["claimed"]} == {
        guest_order_1.order_number,
        guest_order_2.order_number,
    }
    assert {r["order_number"] for r in data["rejected"]} == {
        wrong_email_order.order_number,
        already_registered.order_number,
        legacy_order.order_number,
    }

    # Repeat claim by rightful owner is idempotent
    repeat = client.post(
        "/marketplace/orders/guest/claim",
        headers=v_headers,
        json={"order_number": guest_order_1.order_number},
    )
    assert repeat.status_code == 200
    assert len(repeat.json()["claimed"]) == 0
    assert [o["order_number"] for o in repeat.json()["already_claimed"]] == [
        guest_order_1.order_number
    ]

    # Another customer cannot claim already-claimed order
    steal = client.post(
        "/marketplace/orders/guest/claim",
        headers=other_headers,
        json={"order_number": guest_order_1.order_number},
    )
    assert steal.status_code == 200
    assert len(steal.json()["claimed"]) == 0
    assert [r["order_number"] for r in steal.json()["rejected"]] == [guest_order_1.order_number]


# ---------------------------------------------------------------------------
# 6. Customer Saved Addresses
# ---------------------------------------------------------------------------


def test_saved_addresses_crud_defaults_isolation_and_order_snapshot(
    client: TestClient, db_session: Session
):
    c1 = _make_role_user(db_session, email="addr1@example.com")
    c2 = _make_role_user(db_session, email="addr2@example.com")
    c1_profile = _make_customer_profile(db_session, c1)

    h1 = {"Authorization": f"Bearer {_login(client, c1.email, 'StrongPassword123!')['access_token']}"}
    h2 = {"Authorization": f"Bearer {_login(client, c2.email, 'StrongPassword123!')['access_token']}"}

    snapshot = {
        "address_line_1": "100 Indiranagar",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560038",
        "country_code": "IN",
    }
    order = _make_order(
        db_session,
        customer_email=c1.email,
        customer_id=c1_profile.id,
        shipping_address=snapshot,
    )

    # Validation checks: bad Indian PIN, extra customer_id blocked
    assert (
        client.post(
            "/customers/me/addresses",
            headers=h1,
            json={
                "full_name": "Asha Rao",
                "phone_number": "+919876543210",
                "address_line_1": "12 MG Road",
                "city": "Bengaluru",
                "state_province": "Karnataka",
                "postal_code": "00123",
                "country_code": "IN",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/customers/me/addresses",
            headers=h1,
            json={
                "customer_id": str(c1_profile.id),
                "full_name": "Asha Rao",
                "phone_number": "+919876543210",
                "address_line_1": "12 MG Road",
                "city": "Bengaluru",
                "state_province": "Karnataka",
                "postal_code": "560001",
                "country_code": "IN",
            },
        ).status_code
        == 422
    )

    # Create Indian default shipping + billing address
    r1 = client.post(
        "/customers/me/addresses",
        headers=h1,
        json={
            "full_name": "Asha Rao",
            "phone_number": "+919876543210",
            "address_line_1": "100 Indiranagar",
            "landmark": "Near Metro",
            "city": "Bengaluru",
            "state_province": "Karnataka",
            "postal_code": "560038",
            "country_code": "in",
            "address_label": "Home",
            "is_default_shipping": True,
            "is_default_billing": True,
        },
    )
    assert r1.status_code == 201
    a1 = r1.json()
    assert a1["country_code"] == "IN"
    assert a1["is_default_shipping"] is True
    assert a1["is_default_billing"] is True

    # Create international address (US)
    r2 = client.post(
        "/customers/me/addresses",
        headers=h1,
        json={
            "full_name": "Asha Rao",
            "phone_number": "+14155550199",
            "address_line_1": "500 Market St",
            "city": "San Francisco",
            "state_province": "CA",
            "postal_code": "94105-1234",
            "country_code": "US",
            "address_label": "Work",
        },
    )
    assert r2.status_code == 201
    a2 = r2.json()

    # Cross-customer access blocked
    assert client.get(f"/customers/me/addresses/{a1['id']}", headers=h2).status_code == 404
    assert (
        client.patch(
            f"/customers/me/addresses/{a1['id']}", headers=h2, json={"city": "Hack"}
        ).status_code
        == 404
    )
    assert client.delete(f"/customers/me/addresses/{a1['id']}", headers=h2).status_code == 404
    assert (
        client.post(f"/customers/me/addresses/{a1['id']}/default-shipping", headers=h2).status_code
        == 404
    )

    # Switch default shipping to a2; a1 keeps default billing
    sw = client.post(f"/customers/me/addresses/{a2['id']}/default-shipping", headers=h1)
    assert sw.status_code == 200
    assert sw.json()["is_default_shipping"] is True
    assert client.get(f"/customers/me/addresses/{a1['id']}", headers=h1).json()["is_default_shipping"] is False
    assert client.get(f"/customers/me/addresses/{a1['id']}", headers=h1).json()["is_default_billing"] is True

    # Update & delete a1 -> historical order shipping_address snapshot MUST be untouched
    assert (
        client.patch(
            f"/customers/me/addresses/{a1['id']}",
            headers=h1,
            json={"address_line_1": "999 Changed Street"},
        ).status_code
        == 200
    )
    assert client.delete(f"/customers/me/addresses/{a1['id']}", headers=h1).status_code == 200

    db_session.refresh(order)
    assert order.shipping_address == snapshot


# ---------------------------------------------------------------------------
# 7. Real PostgreSQL Concurrency & Migration Safety Tests
# ---------------------------------------------------------------------------


def test_postgres_r5_migration_concurrency_and_constraints():
    with ephemeral_pg_session_factory() as (pg_engine, pg_factory):
        # Seed baseline records while at head
        with pg_factory() as seed:
            user = _make_role_user(seed, email="pg.r5@example.com", is_verified=True)
            other = _make_role_user(seed, email="pg.r5.other@example.com", is_verified=True)
            customer = _make_customer_profile(seed, user)
            order = _make_order(seed, customer_email=user.email)
            addr_a = CustomerAddress(
                customer_id=customer.id,
                full_name="Asha Rao",
                phone_number="+919876543210",
                address_line_1="10 First Ave",
                city="Bengaluru",
                state_province="Karnataka",
                postal_code="560001",
                country_code="IN",
                is_default_shipping=True,
            )
            addr_b = CustomerAddress(
                customer_id=customer.id,
                full_name="Asha Rao",
                phone_number="+919876543210",
                address_line_1="20 Second Ave",
                city="Mumbai",
                state_province="Maharashtra",
                postal_code="400001",
                country_code="IN",
                is_default_shipping=False,
            )
            seed.add_all([addr_a, addr_b])
            seed.commit()
            user_id, other_id, customer_id = user.id, other.id, customer.id
            order_number = order.order_number
            addr_a_id, addr_b_id = addr_a.id, addr_b.id

            _, raw_refresh = issue_refresh_token(seed, user)
            reset_tokens: list[str] = []
            request_password_reset(
                seed,
                email=user.email,
                delivery_hook=lambda _e, tok, _exp: reset_tokens.append(tok),
            )
            raw_reset = reset_tokens[0]

        # 1. Concurrent refresh token rotation -> only 1 succeeds, loser triggers family revocation
        def _do_refresh(_):
            with pg_factory() as s:
                try:
                    return ("ok", rotate_refresh_token(s, raw_refresh))
                except RefreshTokenReuseError:
                    return ("reuse", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            refresh_results = list(pool.map(_do_refresh, range(2)))
        outcomes = sorted(r[0] for r in refresh_results)
        assert outcomes == ["ok", "reuse"], refresh_results
        with pg_factory() as verify_s:
            active_count = (
                verify_s.query(RefreshToken)
                .filter(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
                .count()
            )
            assert active_count == 0

        # 2. Concurrent password reset consumption -> exactly 1 succeeds
        def _do_reset(_):
            with pg_factory() as s:
                try:
                    confirm_password_reset(s, raw_token=raw_reset, new_password="PgResetPassword1!")
                    return "ok"
                except ValueError:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            reset_results = list(pool.map(_do_reset, range(2)))
        assert sorted(reset_results) == ["ok", "rejected"], reset_results

        # 3. Concurrent guest order claiming -> idempotent, zero errors
        def _do_claim(_):
            with pg_factory() as s:
                u = s.get(User, user_id)
                res = claim_guest_orders(
                    s, user=u, customer_id=customer_id, order_numbers=[order_number]
                )
                return (len(res["claimed"]), len(res["already_claimed"]))

        with ThreadPoolExecutor(max_workers=2) as pool:
            claim_results = list(pool.map(_do_claim, range(2)))
        assert sorted(claim_results) == [(0, 1), (1, 0)], claim_results

        # 4. Concurrent default shipping address updates -> exactly 1 default remains
        def _do_default(target_id):
            with pg_factory() as s:
                set_default_shipping_address(s, customer_id=customer_id, address_id=target_id)
                return "ok"

        with ThreadPoolExecutor(max_workers=4) as pool:
            default_results = list(pool.map(_do_default, [addr_a_id, addr_b_id, addr_a_id, addr_b_id]))
        assert default_results == ["ok", "ok", "ok", "ok"]
        with pg_factory() as verify_s:
            defaults = (
                verify_s.query(CustomerAddress)
                .filter(
                    CustomerAddress.customer_id == customer_id,
                    CustomerAddress.is_default_shipping.is_(True),
                )
                .all()
            )
            assert len(defaults) == 1

        # 5. Migration downgrade -> r5a6b7c8d9e0 and re-upgrade -> s6b7c8d9e0f1 preserves existing rows
        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = pg_engine.url.render_as_string(hide_password=False)
            alembic_cfg = AlembicConfig()
            alembic_cfg.set_main_option("path_separator", "os")
            alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
            alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))

            command.downgrade(alembic_cfg, "r5a6b7c8d9e0")
            with pg_engine.connect() as conn:
                assert conn.execute(text("SELECT count(*) FROM users WHERE id = :id"), {"id": user_id}).scalar() == 1
                assert conn.execute(text("SELECT count(*) FROM orders WHERE order_number = :num"), {"num": order_number}).scalar() == 1

            command.upgrade(alembic_cfg, "head")
            with pg_engine.connect() as conn:
                assert conn.execute(text("SELECT token_version FROM users WHERE id = :id"), {"id": user_id}).scalar() == 0
                assert conn.execute(text("SELECT count(*) FROM users WHERE id = :id"), {"id": other_id}).scalar() == 1
        finally:
            settings.DATABASE_URL = orig_url

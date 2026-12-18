from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.core.jwt import decode_access_token


def test_register_assigns_customer_role_and_login_includes_roles(
    client: TestClient,
):
    reg = client.post(
        "/auth/register",
        json={
            "first_name": "Priya",
            "last_name": "Sharma",
            "email": "priya.customer@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201
    reg_data = reg.json()
    assert reg_data["roles"] == ["CUSTOMER"]

    login = client.post(
        "/auth/login",
        json={
            "email": "priya.customer@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert login.status_code == 200
    token = login.json()["access_token"]
    payload = decode_access_token(token)
    assert payload is not None
    assert payload["roles"] == ["CUSTOMER"]

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["roles"] == ["CUSTOMER"]


def test_creating_business_adds_seller_role_and_starts_pending_approval(
    client: TestClient,
):
    client.post(
        "/auth/register",
        json={
            "first_name": "Arjun",
            "email": "arjun.seller@example.com",
            "password": "StrongPassword123!",
        },
    )
    token = client.post(
        "/auth/login",
        json={
            "email": "arjun.seller@example.com",
            "password": "StrongPassword123!",
        },
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    biz = client.post(
        "/businesses/",
        json={
            "name": "Arjun Plants",
            "slug": "arjun-plants",
            "business_type": "retail",
        },
        headers=headers,
    )
    assert biz.status_code == 201
    biz_data = biz.json()
    assert biz_data["status"] == "active"
    assert biz_data["approval_status"] == "pending"

    me = client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    assert set(me.json()["roles"]) == {"CUSTOMER", "SELLER"}


def test_admin_seller_lifecycle_approve_suspend_reject_and_rbac(
    client: TestClient,
    create_user,
    create_marketplace_admin,
    auth_headers,
):
    seller_user = create_user(email="seller_lifecycle@example.com")
    admin_user = create_marketplace_admin(email="admin_lifecycle@example.com")
    seller_headers = auth_headers(seller_user)
    admin_headers = auth_headers(admin_user)

    biz1 = client.post(
        "/businesses/",
        json={
            "name": "Green Nursery",
            "slug": "green-nursery",
            "business_type": "retail",
        },
        headers=seller_headers,
    ).json()
    biz2 = client.post(
        "/businesses/",
        json={
            "name": "Sketchy Store",
            "slug": "sketchy-store",
            "business_type": "retail",
        },
        headers=seller_headers,
    ).json()

    # Non-admin cannot access /admin/sellers endpoints
    assert client.get("/admin/sellers/", headers=seller_headers).status_code == 403
    assert (
        client.post(
            f"/admin/sellers/{biz1['id']}/approve",
            headers=seller_headers,
        ).status_code
        == 403
    )

    # Admin lists pending sellers
    listing = client.get(
        "/admin/sellers/?approval_status=pending",
        headers=admin_headers,
    )
    assert listing.status_code == 200
    assert listing.json()["total"] == 2

    # Admin approves biz1 with 12% commission
    approved = client.post(
        f"/admin/sellers/{biz1['id']}/approve",
        json={"default_commission_rate": "0.1200"},
        headers=admin_headers,
    )
    assert approved.status_code == 200
    approved_data = approved.json()
    assert approved_data["approval_status"] == "approved"
    assert approved_data["approved_at"] is not None
    assert Decimal(approved_data["default_commission_rate"]) == Decimal("0.1200")

    # Approved seller cannot be rejected (must use suspend)
    reject_approved = client.post(
        f"/admin/sellers/{biz1['id']}/reject",
        json={"reason": "Cannot reject approved"},
        headers=admin_headers,
    )
    assert reject_approved.status_code == 400

    # Admin suspends biz1
    suspended = client.post(
        f"/admin/sellers/{biz1['id']}/suspend",
        json={"reason": "Policy violation"},
        headers=admin_headers,
    )
    assert suspended.status_code == 200
    assert suspended.json()["approval_status"] == "suspended"
    assert suspended.json()["rejection_reason"] == "Policy violation"

    # Admin rejects pending biz2
    rejected = client.post(
        f"/admin/sellers/{biz2['id']}/reject",
        json={"reason": "Incomplete KYC"},
        headers=admin_headers,
    )
    assert rejected.status_code == 200
    assert rejected.json()["approval_status"] == "rejected"
    assert rejected.json()["rejection_reason"] == "Incomplete KYC"

    # Unknown seller returns 404
    assert (
        client.get(
            f"/admin/sellers/{uuid.uuid4()}",
            headers=admin_headers,
        ).status_code
        == 404
    )

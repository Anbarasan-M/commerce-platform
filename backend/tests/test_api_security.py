from fastapi.testclient import TestClient

from app.core.config import settings


def test_auth_login_rate_limiting_returns_429_with_retry_after(
    client: TestClient,
    create_user,
    monkeypatch,
):
    create_user(email="ratelimit@example.com", password="ValidPassword1!")
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_REQUESTS", 3)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_WINDOW_SECONDS", 60)

    for _ in range(3):
        resp = client.post(
            "/auth/login",
            json={"email": "ratelimit@example.com", "password": "WrongPassword1!"},
        )
        assert resp.status_code == 401

    blocked = client.post(
        "/auth/login",
        json={"email": "ratelimit@example.com", "password": "ValidPassword1!"},
    )
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_cors_allows_configured_origin_and_blocks_unknown_origin(client: TestClient):
    allowed = client.options(
        "/health",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert allowed.headers.get("access-control-allow-credentials") == "true"

    disallowed = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in disallowed.headers


def test_mass_assignment_extra_privileged_fields_ignored(
    client: TestClient,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    # Registration ignores is_active=False / is_verified=True / role="owner"
    reg_resp = client.post(
        "/auth/register",
        json={
            "first_name": "Mass",
            "email": "mass@example.com",
            "password": "StrongPassword123!",
            "is_active": False,
            "is_verified": True,
            "role": "superadmin",
        },
    )
    assert reg_resp.status_code == 201
    reg_data = reg_resp.json()
    assert reg_data["is_active"] is True
    assert reg_data["is_verified"] is False

    # Business update ignores status="inactive"
    owner = create_user(email="massbiz@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    patch_resp = client.patch(
        f"/businesses/{biz.id}",
        json={"name": "Updated Biz", "status": "inactive"},
        headers=auth_headers(owner),
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["name"] == "Updated Biz"
    assert patch_resp.json()["status"] == "active"


def test_input_validation_rejects_oversized_fields_422(
    client: TestClient,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    owner = create_user(email="bounds@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    headers = auth_headers(owner)

    # Oversized business description (> 2000 chars)
    resp_biz = client.patch(
        f"/businesses/{biz.id}",
        json={"description": "x" * 2001},
        headers=headers,
    )
    assert resp_biz.status_code == 422

    # Oversized store logo_url (> 500 chars)
    resp_store = client.post(
        f"/businesses/{biz.id}/stores",
        json={
            "name": "Store One",
            "slug": "store-one",
            "logo_url": "https://example.com/" + ("a" * 500),
        },
        headers=headers,
    )
    assert resp_store.status_code == 422

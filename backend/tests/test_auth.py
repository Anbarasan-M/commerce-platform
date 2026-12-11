from fastapi.testclient import TestClient


def test_register_user_success(client: TestClient):
    response = client.post(
        "/auth/register",
        json={
            "first_name": "Alice",
            "last_name": "Smith",
            "email": "Alice@Example.com",
            "password": "StrongPassword123!",
            "phone": "+919876543210",
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["email"] == "alice@example.com"
    assert data["first_name"] == "Alice"
    assert data["last_name"] == "Smith"
    assert data["is_active"] is True
    assert data["is_verified"] is False
    assert "password" not in data
    assert "password_hash" not in data


def test_register_duplicate_email_returns_409(client: TestClient, create_user):
    create_user(email="taken@example.com")

    response = client.post(
        "/auth/register",
        json={
            "first_name": "Bob",
            "email": "TAKEN@example.com",
            "password": "StrongPassword123!",
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "An account with this email already exists"


def test_register_short_password_returns_422(client: TestClient):
    response = client.post(
        "/auth/register",
        json={
            "first_name": "Bob",
            "email": "bob@example.com",
            "password": "short",
        },
    )

    assert response.status_code == 422


def test_login_success_returns_bearer_token(client: TestClient, create_user):
    create_user(email="login@example.com", password="MyPassword123!")

    response = client.post(
        "/auth/login",
        json={"email": "LOGIN@example.com", "password": "MyPassword123!"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["token_type"] == "bearer"
    assert isinstance(data["access_token"], str)
    assert len(data["access_token"]) > 0


def test_login_wrong_password_returns_401(client: TestClient, create_user):
    create_user(email="user@example.com", password="CorrectPassword1!")

    response = client.post(
        "/auth/login",
        json={"email": "user@example.com", "password": "WrongPassword1!"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid email or password"


def test_login_inactive_user_returns_401(client: TestClient, create_user):
    create_user(
        email="inactive@example.com",
        password="CorrectPassword1!",
        is_active=False,
    )

    response = client.post(
        "/auth/login",
        json={"email": "inactive@example.com", "password": "CorrectPassword1!"},
    )

    assert response.status_code == 401


def test_get_me_success(client: TestClient, create_user, auth_headers):
    user = create_user(email="me@example.com", first_name="Me")

    response = client.get("/auth/me", headers=auth_headers(user))

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(user.id)
    assert data["email"] == "me@example.com"
    assert data["first_name"] == "Me"


def test_get_me_unauthenticated_returns_401(client: TestClient):
    response = client.get("/auth/me")
    assert response.status_code == 401


def test_get_me_inactive_user_returns_401(
    client: TestClient, create_user, auth_headers
):
    user = create_user(is_active=False)

    response = client.get("/auth/me", headers=auth_headers(user))
    assert response.status_code == 401


def test_password_hashing_uses_salted_argon2_and_verifies():
    from app.core.security import hash_password, verify_password

    h1 = hash_password("StrongPassword123!")
    h2 = hash_password("StrongPassword123!")

    assert h1.startswith("$argon2")
    assert h1 != h2
    assert verify_password("StrongPassword123!", h1) is True
    assert verify_password("WrongPassword123!", h1) is False


def test_jwt_rejects_expired_token(client: TestClient, create_user):
    from datetime import datetime, timedelta, timezone
    import jwt

    from app.core.config import settings
    from app.core.jwt import decode_access_token

    user = create_user(email="expired@example.com")
    expired_token = jwt.encode(
        {
            "sub": str(user.id),
            "type": "access",
            "exp": datetime.now(timezone.utc) - timedelta(minutes=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )

    assert decode_access_token(expired_token) is None
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {expired_token}"})
    assert resp.status_code == 401


def test_jwt_rejects_token_missing_exp_or_wrong_type(client: TestClient, create_user):
    from datetime import datetime, timedelta, timezone
    import jwt

    from app.core.config import settings
    from app.core.jwt import decode_access_token

    user = create_user(email="claims@example.com")

    token_no_exp = jwt.encode(
        {"sub": str(user.id), "type": "access"},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    assert decode_access_token(token_no_exp) is None
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {token_no_exp}"}).status_code
        == 401
    )

    refresh_like_token = jwt.encode(
        {
            "sub": str(user.id),
            "type": "refresh",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    assert decode_access_token(refresh_like_token) is None
    assert (
        client.get(
            "/auth/me", headers={"Authorization": f"Bearer {refresh_like_token}"}
        ).status_code
        == 401
    )


def test_jwt_rejects_tampered_and_wrong_secret_tokens(client: TestClient, create_user):
    from datetime import datetime, timedelta, timezone
    import jwt

    from app.core.config import settings
    from app.core.jwt import create_access_token, decode_access_token

    user = create_user(email="tamper@example.com")
    valid_token = create_access_token(str(user.id))
    parts = valid_token.split(".")
    tampered_token = f"{parts[0]}.{parts[1]}.tamperedsig"
    assert decode_access_token(tampered_token) is None

    wrong_secret_token = jwt.encode(
        {
            "sub": str(user.id),
            "type": "access",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        },
        "completely-different-secret-key",
        algorithm=settings.JWT_ALGORITHM,
    )
    assert decode_access_token(wrong_secret_token) is None
    assert (
        client.get(
            "/auth/me", headers={"Authorization": f"Bearer {wrong_secret_token}"}
        ).status_code
        == 401
    )


def test_register_and_login_reject_oversized_password_422(client: TestClient):
    oversized = "A" * 129
    reg_resp = client.post(
        "/auth/register",
        json={
            "first_name": "Alice",
            "email": "oversized@example.com",
            "password": oversized,
        },
    )
    assert reg_resp.status_code == 422

    login_resp = client.post(
        "/auth/login",
        json={
            "email": "oversized@example.com",
            "password": oversized,
        },
    )
    assert login_resp.status_code == 422

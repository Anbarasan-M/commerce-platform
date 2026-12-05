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

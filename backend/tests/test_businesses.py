import uuid

from fastapi.testclient import TestClient


def test_create_business_success(client: TestClient, create_user, auth_headers):
    user = create_user()

    response = client.post(
        "/businesses/",
        json={
            "name": "Nova Retail",
            "slug": "  Nova-Retail  ",
            "description": "Online electronics",
            "business_type": "retail",
            "country_code": "in",
            "currency": "inr",
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "Nova Retail"
    assert data["slug"] == "nova-retail"
    assert data["country_code"] == "IN"
    assert data["currency"] == "INR"
    assert data["status"] == "active"


def test_create_business_unauthenticated_returns_401(client: TestClient):
    response = client.post(
        "/businesses/",
        json={"name": "Nova", "slug": "nova", "business_type": "retail"},
    )
    assert response.status_code == 401


def test_list_my_businesses_returns_only_users_businesses(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    other_user = create_user()
    my_biz, _ = create_business_with_membership(user=user, name="My Biz")
    create_business_with_membership(user=other_user, name="Other Biz")

    response = client.get("/businesses/", headers=auth_headers(user))

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == str(my_biz.id)


def test_get_business_by_id_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="staff")

    response = client.get(
        f"/businesses/{business.id}",
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    assert response.json()["id"] == str(business.id)


def test_get_business_non_member_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    response = client.get(
        f"/businesses/{business.id}",
        headers=auth_headers(outsider),
    )

    assert response.status_code == 403


def test_get_business_unknown_id_returns_403(
    client: TestClient, create_user, auth_headers
):
    user = create_user()

    response = client.get(
        f"/businesses/{uuid.uuid4()}",
        headers=auth_headers(user),
    )

    assert response.status_code == 403


def test_update_business_as_admin_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="admin")

    response = client.patch(
        f"/businesses/{business.id}",
        json={"name": "  Updated Biz  ", "slug": "  Updated-Biz  "},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Updated Biz"
    assert data["slug"] == "updated-biz"


def test_update_business_as_staff_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="staff")

    response = client.patch(
        f"/businesses/{business.id}",
        json={"name": "New Name"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403


def test_update_business_duplicate_slug_returns_409(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    create_business_with_membership(user=user, slug="taken-slug")
    biz_2, _ = create_business_with_membership(user=user, slug="biz-two")

    response = client.patch(
        f"/businesses/{biz_2.id}",
        json={"slug": "taken-slug"},
        headers=auth_headers(user),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Business slug already exists"


def test_deactivate_business_as_owner_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.delete(
        f"/businesses/{business.id}",
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "inactive"


def test_deactivate_business_as_admin_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="admin")

    response = client.delete(
        f"/businesses/{business.id}",
        headers=auth_headers(user),
    )

    assert response.status_code == 403

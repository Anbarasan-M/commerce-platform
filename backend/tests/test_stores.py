import uuid

from fastapi.testclient import TestClient


def test_create_store_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.post(
        f"/businesses/{business.id}/stores",
        json={
            "name": "Flagship Store",
            "slug": "  Flagship-Store  ",
            "description": "Primary storefront",
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["business_id"] == str(business.id)
    assert data["name"] == "Flagship Store"
    assert data["slug"] == "flagship-store"
    assert data["status"] == "active"


def test_create_second_store_for_same_business_returns_409(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    create_store(business=business, slug="first-store")

    response = client.post(
        f"/businesses/{business.id}/stores",
        json={"name": "Second Store", "slug": "second-store"},
        headers=auth_headers(user),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "This business already has a store"


def test_create_store_duplicate_slug_across_businesses_returns_409(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    biz_1, _ = create_business_with_membership(user=user, role="owner")
    create_store(business=biz_1, slug="shared-slug")
    biz_2, _ = create_business_with_membership(user=user, role="owner")

    response = client.post(
        f"/businesses/{biz_2.id}/stores",
        json={"name": "Biz 2 Store", "slug": "shared-slug"},
        headers=auth_headers(user),
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "This store slug is already taken"


def test_create_store_as_staff_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="staff")

    response = client.post(
        f"/businesses/{business.id}/stores",
        json={"name": "Staff Store", "slug": "staff-store"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403


def test_get_store_by_id_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="admin")
    store = create_store(business=business)

    response = client.get(
        f"/businesses/{business.id}/stores/{store.id}",
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    assert response.json()["id"] == str(store.id)


def test_get_store_not_found_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.get(
        f"/businesses/{business.id}/stores/{uuid.uuid4()}",
        headers=auth_headers(user),
    )

    assert response.status_code == 404


def test_list_business_stores_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    response = client.get(
        f"/businesses/{business.id}/stores",
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == str(store.id)


def test_update_store_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business, slug="old-store")

    response = client.patch(
        f"/businesses/{business.id}/stores/{store.id}",
        json={"name": "  Renamed Store  ", "slug": "  Renamed-Store  "},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Renamed Store"
    assert data["slug"] == "renamed-store"


def test_update_store_not_found_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.patch(
        f"/businesses/{business.id}/stores/{uuid.uuid4()}",
        json={"name": "Missing"},
        headers=auth_headers(user),
    )

    assert response.status_code == 404


def test_deactivate_store_success_and_repeat_returns_409(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    first = client.delete(
        f"/businesses/{business.id}/stores/{store.id}",
        headers=auth_headers(user),
    )
    assert first.status_code == 200
    assert first.json()["status"] == "inactive"

    second = client.delete(
        f"/businesses/{business.id}/stores/{store.id}",
        headers=auth_headers(user),
    )
    assert second.status_code == 409
    assert second.json()["detail"] == "Store is already inactive"

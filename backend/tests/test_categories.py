import uuid

from fastapi.testclient import TestClient


def test_create_category_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.post(
        f"/businesses/{business.id}/categories",
        json={
            "name": "  Footwear  ",
            "slug": "  Footwear  ",
            "description": "Shoes and sandals",
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["business_id"] == str(business.id)
    assert data["name"] == "Footwear"
    assert data["slug"] == "footwear"
    assert data["parent_id"] is None
    assert data["status"] == "active"


def test_create_child_category_and_list_tree(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_category,
):
    owner_user = create_user()
    biz, _ = create_business_with_membership(user=owner_user, role="owner")
    parent = create_category(business=biz, name="Apparel", slug="apparel")

    child_resp = client.post(
        f"/businesses/{biz.id}/categories",
        json={
            "name": "T-Shirts",
            "slug": "t-shirts",
            "parent_id": str(parent.id),
        },
        headers=auth_headers(owner_user),
    )
    assert child_resp.status_code == 201
    assert child_resp.json()["parent_id"] == str(parent.id)

    list_resp = client.get(
        f"/businesses/{biz.id}/categories",
        headers=auth_headers(owner_user),
    )
    assert list_resp.status_code == 200
    tree = list_resp.json()
    assert len(tree) == 1
    assert tree[0]["id"] == str(parent.id)
    assert len(tree[0]["children"]) == 1
    assert tree[0]["children"][0]["slug"] == "t-shirts"


def test_create_category_duplicate_slug_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    create_category(business=business, slug="electronics")

    response = client.post(
        f"/businesses/{business.id}/categories",
        json={"name": "Electronics", "slug": "ELECTRONICS"},
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "A category with this slug already exists"


def test_create_category_invalid_parent_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="admin")

    response = client.post(
        f"/businesses/{business.id}/categories",
        json={
            "name": "Sub",
            "slug": "sub",
            "parent_id": str(uuid.uuid4()),
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid parent category"


def test_create_category_as_staff_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="staff")

    response = client.post(
        f"/businesses/{business.id}/categories",
        json={"name": "Denied", "slug": "denied"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403


def test_update_category_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    category = create_category(business=business, name="Old", slug="old")

    response = client.patch(
        f"/businesses/{business.id}/categories/{category.id}",
        json={"name": "  New Name  ", "slug": "  New-Slug  "},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "New Name"
    assert data["slug"] == "new-slug"


def test_update_category_self_parent_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    category = create_category(business=business)

    response = client.patch(
        f"/businesses/{business.id}/categories/{category.id}",
        json={"parent_id": str(category.id)},
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "A category cannot be its own parent"


def test_deactivate_category_success_and_repeat_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    category = create_category(business=business)

    first = client.delete(
        f"/businesses/{business.id}/categories/{category.id}",
        headers=auth_headers(user),
    )
    assert first.status_code == 200
    assert first.json()["status"] == "inactive"

    second = client.delete(
        f"/businesses/{business.id}/categories/{category.id}",
        headers=auth_headers(user),
    )
    assert second.status_code == 400
    assert second.json()["detail"] == "Category is already inactive"

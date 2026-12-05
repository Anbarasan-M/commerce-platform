import uuid

from fastapi.testclient import TestClient


def _products_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/stores/{store_id}/products"


def test_create_product_success_as_owner(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    payload = {
        "name": "  Wireless Mouse  ",
        "slug": "  Wireless-Mouse  ",
        "description": "Ergonomic wireless mouse",
        "brand": "LogiTech",
        "category_ids": [],
    }

    response = client.post(
        _products_url(business.id, store.id),
        json=payload,
        headers=auth_headers(user),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["business_id"] == str(business.id)
    assert data["store_id"] == str(store.id)
    assert data["name"] == "Wireless Mouse"
    assert data["slug"] == "wireless-mouse"
    assert data["description"] == "Ergonomic wireless mouse"
    assert data["brand"] == "LogiTech"
    assert data["status"] == "draft"
    assert data["categories"] == []


def test_create_product_with_categories_as_admin(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="admin")
    store = create_store(business=business)
    cat_1 = create_category(business=business, name="Accessories", slug="accessories")
    cat_2 = create_category(business=business, name="Peripherals", slug="peripherals")

    payload = {
        "name": "Mechanical Keyboard",
        "slug": "mechanical-keyboard",
        "category_ids": [str(cat_1.id), str(cat_2.id)],
    }

    response = client.post(
        _products_url(business.id, store.id),
        json=payload,
        headers=auth_headers(user),
    )

    assert response.status_code == 201
    data = response.json()
    returned_cat_ids = {c["id"] for c in data["categories"]}
    assert returned_cat_ids == {str(cat_1.id), str(cat_2.id)}


def test_create_product_unauthenticated_returns_401(
    client: TestClient,
):
    response = client.post(
        _products_url(uuid.uuid4(), uuid.uuid4()),
        json={"name": "Sample", "slug": "sample"},
    )

    assert response.status_code == 401


def test_create_product_invalid_token_returns_401(
    client: TestClient,
):
    response = client.post(
        _products_url(uuid.uuid4(), uuid.uuid4()),
        json={"name": "Sample", "slug": "sample"},
        headers={"Authorization": "Bearer invalid.jwt.token"},
    )

    assert response.status_code == 401


def test_create_product_forbidden_for_disallowed_role(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="staff")
    store = create_store(business=business)

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "Sample", "slug": "sample"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "You don't have permission to perform this action"


def test_create_product_forbidden_for_non_member(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "Sample", "slug": "sample"},
        headers=auth_headers(outsider),
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "You don't have access to this business"


def test_create_product_inactive_business_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(
        user=user, role="owner", business_status="inactive"
    )
    store = create_store(business=business)

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "Sample", "slug": "sample"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "This business is inactive"


def test_create_product_store_not_found_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.post(
        _products_url(business.id, uuid.uuid4()),
        json={"name": "Sample", "slug": "sample"},
        headers=auth_headers(user),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Store not found"


def test_create_product_inactive_store_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business, status="inactive")

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "Sample", "slug": "sample"},
        headers=auth_headers(user),
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "This store is inactive"


def test_create_product_duplicate_slug_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    payload = {"name": "USB-C Hub", "slug": "usb-c-hub"}
    first = client.post(
        _products_url(business.id, store.id),
        json=payload,
        headers=auth_headers(user),
    )
    assert first.status_code == 201

    duplicate = client.post(
        _products_url(business.id, store.id),
        json={"name": "Another Hub", "slug": "USB-C-Hub"},
        headers=auth_headers(user),
    )
    assert duplicate.status_code == 400
    assert duplicate.json()["detail"] == "A product with this slug already exists"


def test_create_product_invalid_or_cross_business_category_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
):
    user = create_user()
    business_a, _ = create_business_with_membership(user=user, role="owner")
    store_a = create_store(business=business_a)

    business_b, _ = create_business_with_membership(user=user, role="owner")
    foreign_category = create_category(business=business_b, slug="foreign-cat")

    response = client.post(
        _products_url(business_a.id, store_a.id),
        json={
            "name": "Monitor Stand",
            "slug": "monitor-stand",
            "category_ids": [str(foreign_category.id)],
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "One or more categories are invalid"


def test_create_product_inactive_category_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)
    inactive_cat = create_category(business=business, status="inactive")

    response = client.post(
        _products_url(business.id, store.id),
        json={
            "name": "Laptop Stand",
            "slug": "laptop-stand",
            "category_ids": [str(inactive_cat.id)],
        },
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "One or more categories are invalid"


def test_create_product_whitespace_only_name_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "   ", "slug": "valid-slug"},
        headers=auth_headers(user),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Product name cannot be empty"


def test_create_product_validation_error_returns_422(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    response = client.post(
        _products_url(business.id, store.id),
        json={"name": "A", "slug": "s"},
        headers=auth_headers(user),
    )

    assert response.status_code == 422



def test_list_products_success_as_staff_excludes_inactive_and_other_stores(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
    create_product,
):
    staff_user = create_user()
    business, _ = create_business_with_membership(user=staff_user, role="staff")
    store = create_store(business=business)
    category = create_category(business=business, name="Accessories", slug="accessories")

    create_product(
        business=business,
        store=store,
        name="Zebra Cable",
        status="active",
        categories=[category],
    )
    create_product(business=business, store=store, name="Alpha Adapter", status="draft")
    create_product(business=business, store=store, name="Hidden Item", status="inactive")

    other_biz, _ = create_business_with_membership(user=staff_user, role="owner")
    other_store = create_store(business=other_biz)
    create_product(business=other_biz, store=other_store, name="Foreign Product")

    response = client.get(
        _products_url(business.id, store.id),
        headers=auth_headers(staff_user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["page"] == 1
    assert data["page_size"] == 10
    assert data["total_pages"] == 1
    assert [item["name"] for item in data["items"]] == ["Alpha Adapter", "Zebra Cable"]
    assert data["items"][1]["categories"][0]["id"] == str(category.id)


def test_list_products_empty_store_returns_zero_totals(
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
        _products_url(business.id, store.id),
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    assert response.json() == {
        "items": [],
        "total": 0,
        "page": 1,
        "page_size": 10,
        "total_pages": 0,
    }


def test_list_products_pagination(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    for name in ["Echo", "Alpha", "Delta", "Bravo", "Charlie"]:
        create_product(business=business, store=store, name=name)

    response = client.get(
        _products_url(business.id, store.id),
        params={"page": 2, "page_size": 2},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 5
    assert data["page"] == 2
    assert data["page_size"] == 2
    assert data["total_pages"] == 3
    assert [item["name"] for item in data["items"]] == ["Charlie", "Delta"]


def test_list_products_filter_by_category_id(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
    create_product,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)
    cat_a = create_category(business=business, name="Cat A", slug="cat-a")
    cat_b = create_category(business=business, name="Cat B", slug="cat-b")

    create_product(business=business, store=store, name="Item A", categories=[cat_a])
    create_product(business=business, store=store, name="Item B", categories=[cat_b])

    response = client.get(
        _products_url(business.id, store.id),
        params={"category_id": str(cat_a.id)},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["name"] == "Item A"


def test_list_products_invalid_or_inactive_category_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_category,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)
    inactive_cat = create_category(business=business, status="inactive")

    for bad_cat_id in [uuid.uuid4(), inactive_cat.id]:
        response = client.get(
            _products_url(business.id, store.id),
            params={"category_id": str(bad_cat_id)},
            headers=auth_headers(user),
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid category"


def test_list_products_search_by_name_case_insensitive_and_trimmed(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    create_product(business=business, store=store, name="Wireless Mouse")
    create_product(business=business, store=store, name="Gaming Mousepad")
    create_product(business=business, store=store, name="Mechanical Keyboard")

    response = client.get(
        _products_url(business.id, store.id),
        params={"search": "  MOUSE  "},
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert [item["name"] for item in data["items"]] == [
        "Gaming Mousepad",
        "Wireless Mouse",
    ]


def test_list_products_unauthenticated_returns_401(client: TestClient):
    response = client.get(_products_url(uuid.uuid4(), uuid.uuid4()))
    assert response.status_code == 401


def test_list_products_non_member_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    response = client.get(
        _products_url(business.id, store.id),
        headers=auth_headers(outsider),
    )

    assert response.status_code == 403


def test_list_products_inactive_store_returns_403(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business, status="inactive")

    response = client.get(
        _products_url(business.id, store.id),
        headers=auth_headers(user),
    )

    assert response.status_code == 403


def test_list_products_store_not_found_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")

    response = client.get(
        _products_url(business.id, uuid.uuid4()),
        headers=auth_headers(user),
    )

    assert response.status_code == 404


def test_list_products_invalid_pagination_returns_422(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    resp_page = client.get(
        _products_url(business.id, store.id),
        params={"page": 0},
        headers=auth_headers(user),
    )
    assert resp_page.status_code == 422

    resp_size = client.get(
        _products_url(business.id, store.id),
        params={"page_size": 101},
        headers=auth_headers(user),
    )
    assert resp_size.status_code == 422

import uuid

from fastapi.testclient import TestClient

from app.models.inventory import Inventory


def _inventory_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID,
) -> str:
    return (
        f"/businesses/{business_id}/stores/{store_id}"
        f"/products/{product_id}/variants/{variant_id}/inventory"
    )


def _adjustments_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID,
) -> str:
    return f"{_inventory_url(business_id, store_id, product_id, variant_id)}/adjustments"


def _movements_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID,
) -> str:
    return f"{_inventory_url(business_id, store_id, product_id, variant_id)}/movements"


def test_get_inventory_without_record_returns_zero_defaults_as_staff(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    response = client.get(
        _inventory_url(business.id, store.id, product.id, variant.id),
        headers=auth_headers(staff),
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": None,
        "variant_id": str(variant.id),
        "quantity_on_hand": 0,
        "reserved_quantity": 0,
        "available_quantity": 0,
    }


def test_get_inventory_with_existing_record_and_reserved_quantity(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    inventory = Inventory(
        variant_id=variant.id,
        quantity_on_hand=40,
        reserved_quantity=12,
    )
    db_session.add(inventory)
    db_session.commit()
    db_session.refresh(inventory)

    response = client.get(
        _inventory_url(business.id, store.id, product.id, variant.id),
        headers=auth_headers(user),
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": str(inventory.id),
        "variant_id": str(variant.id),
        "quantity_on_hand": 40,
        "reserved_quantity": 12,
        "available_quantity": 28,
    }


def test_get_inventory_inactive_product_or_variant_returns_404_and_draft_allowed(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    user = create_user()
    business, _ = create_business_with_membership(user=user, role="owner")
    store = create_store(business=business)

    draft_product = create_product(business=business, store=store, status="draft")
    draft_prod_variant = create_variant(product=draft_product, status="active")

    inactive_product = create_product(business=business, store=store, status="inactive")
    inactive_prod_variant = create_variant(product=inactive_product, status="active")

    active_product = create_product(business=business, store=store, status="active")
    inactive_variant = create_variant(product=active_product, status="inactive")

    draft_resp = client.get(
        _inventory_url(business.id, store.id, draft_product.id, draft_prod_variant.id),
        headers=auth_headers(user),
    )
    assert draft_resp.status_code == 200
    assert draft_resp.json()["variant_id"] == str(draft_prod_variant.id)

    for prod, var in [
        (inactive_product, inactive_prod_variant),
        (active_product, inactive_variant),
    ]:
        response = client.get(
            _inventory_url(business.id, store.id, prod.id, var.id),
            headers=auth_headers(user),
        )
        assert response.status_code == 404
        assert response.json()["detail"] == "Product variant not found"


def test_get_inventory_cross_business_or_unknown_variant_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    user = create_user()
    biz_a, _ = create_business_with_membership(user=user, role="owner")
    store_a = create_store(business=biz_a)
    prod_a = create_product(business=biz_a, store=store_a, status="active")

    biz_b, _ = create_business_with_membership(user=user, role="owner")
    store_b = create_store(business=biz_b)
    prod_b = create_product(business=biz_b, store=store_b, status="active")
    var_b = create_variant(product=prod_b, status="active")

    for target_prod, target_var in [
        (prod_a.id, uuid.uuid4()),
        (prod_b.id, var_b.id),
    ]:
        response = client.get(
            _inventory_url(biz_a.id, store_a.id, target_prod, target_var),
            headers=auth_headers(user),
        )
        assert response.status_code == 404
        assert response.json()["detail"] == "Product variant not found"


def test_get_inventory_auth_and_store_guards(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business, status="inactive")
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")
    url = _inventory_url(business.id, store.id, product.id, variant.id)

    assert client.get(url).status_code == 401
    assert client.get(url, headers=auth_headers(outsider)).status_code == 403
    assert client.get(url, headers=auth_headers(owner)).status_code == 403


def test_adjust_inventory_add_stock_creates_inventory_and_movement_as_owner(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    adjust_resp = client.post(
        _adjustments_url(business.id, store.id, product.id, variant.id),
        json={"quantity_change": 50, "reason": "  Initial stock  "},
        headers=auth_headers(owner),
    )

    assert adjust_resp.status_code == 200
    data = adjust_resp.json()
    assert data["id"] is not None
    assert data["variant_id"] == str(variant.id)
    assert data["quantity_on_hand"] == 50
    assert data["reserved_quantity"] == 0
    assert data["available_quantity"] == 50

    get_resp = client.get(
        _inventory_url(business.id, store.id, product.id, variant.id),
        headers=auth_headers(owner),
    )
    assert get_resp.status_code == 200
    assert get_resp.json() == data


def test_adjust_inventory_remove_stock_as_admin(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    admin = create_user()
    business, _ = create_business_with_membership(user=admin, role="admin")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")
    url = _adjustments_url(business.id, store.id, product.id, variant.id)

    first = client.post(
        url,
        json={"quantity_change": 30, "reason": "Restock batch"},
        headers=auth_headers(admin),
    )
    assert first.status_code == 200

    second = client.post(
        url,
        json={"quantity_change": -12, "reason": "Damaged units"},
        headers=auth_headers(admin),
    )
    assert second.status_code == 200
    assert second.json()["quantity_on_hand"] == 18
    assert second.json()["available_quantity"] == 18


def test_adjust_inventory_insufficient_stock_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    response = client.post(
        _adjustments_url(business.id, store.id, product.id, variant.id),
        json={"quantity_change": -10, "reason": "Remove stock"},
        headers=auth_headers(owner),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Adjustment would make available stock negative"


def test_adjust_inventory_below_reserved_returns_400(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=20, reserved_quantity=15)
    )
    db_session.commit()

    response = client.post(
        _adjustments_url(business.id, store.id, product.id, variant.id),
        json={"quantity_change": -10, "reason": "Audit correction"},
        headers=auth_headers(owner),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Adjustment would make available stock negative"


def test_adjust_inventory_forbidden_for_staff_and_non_member(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")
    url = _adjustments_url(business.id, store.id, product.id, variant.id)
    payload = {"quantity_change": 10, "reason": "Unauthorized"}

    staff_resp = client.post(url, json=payload, headers=auth_headers(staff))
    assert staff_resp.status_code == 403
    assert staff_resp.json()["detail"] == "You do not have permission to adjust inventory"

    outsider_resp = client.post(url, json=payload, headers=auth_headers(outsider))
    assert outsider_resp.status_code == 403


def test_adjust_inventory_validation_error_returns_422(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")
    url = _adjustments_url(business.id, store.id, product.id, variant.id)

    zero_resp = client.post(
        url,
        json={"quantity_change": 0, "reason": "Zero change"},
        headers=auth_headers(owner),
    )
    assert zero_resp.status_code == 422

    short_reason_resp = client.post(
        url,
        json={"quantity_change": 5, "reason": "ab"},
        headers=auth_headers(owner),
    )
    assert short_reason_resp.status_code == 422


def test_adjust_inventory_inactive_or_missing_variant_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    inactive_variant = create_variant(product=product, status="inactive")

    for target_var_id in [uuid.uuid4(), inactive_variant.id]:
        response = client.post(
            _adjustments_url(business.id, store.id, product.id, target_var_id),
            json={"quantity_change": 10, "reason": "Initial stock"},
            headers=auth_headers(owner),
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Product variant not found"


def test_get_inventory_movements_empty_returns_empty_list(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    response = client.get(
        _movements_url(business.id, store.id, product.id, variant.id),
        headers=auth_headers(staff),
    )

    assert response.status_code == 200
    assert response.json() == []


def test_get_inventory_movements_returns_history_after_adjustments(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(product=product, status="active")

    adj_url = _adjustments_url(business.id, store.id, product.id, variant.id)
    client.post(
        adj_url,
        json={"quantity_change": 50, "reason": "  Initial stock  "},
        headers=auth_headers(owner),
    )
    client.post(
        adj_url,
        json={"quantity_change": -15, "reason": "Order fulfillment"},
        headers=auth_headers(owner),
    )

    response = client.get(
        _movements_url(business.id, store.id, product.id, variant.id),
        headers=auth_headers(owner),
    )

    assert response.status_code == 200
    movements = response.json()
    assert len(movements) == 2
    assert {(m["quantity_change"], m["quantity_after"], m["reason"]) for m in movements} == {
        (50, 50, "Initial stock"),
        (-15, 35, "Order fulfillment"),
    }
    assert all(m["movement_type"] == "adjustment" for m in movements)


def test_get_inventory_movements_missing_variant_returns_404(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")

    response = client.get(
        _movements_url(business.id, store.id, product.id, uuid.uuid4()),
        headers=auth_headers(owner),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Product variant not found"

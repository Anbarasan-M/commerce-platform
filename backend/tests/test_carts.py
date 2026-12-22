from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.models.cart import Cart
from app.models.inventory import Inventory


def _carts_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/stores/{store_id}/carts"


def _current_cart_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"{_carts_url(business_id, store_id)}/current"


def _cart_items_url(business_id: uuid.UUID, store_id: uuid.UUID) -> str:
    return f"{_carts_url(business_id, store_id)}/items"


def _cart_item_detail_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    item_id: uuid.UUID,
) -> str:
    return f"{_cart_items_url(business_id, store_id)}/{item_id}"


def test_create_cart_success(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    response = client.post(_carts_url(business.id, store.id))

    assert response.status_code == 201
    data = response.json()
    assert data["business_id"] == str(business.id)
    assert data["store_id"] == str(store.id)
    assert data["customer_id"] is None
    assert data["status"] == "active"
    assert data["expires_at"] is not None
    assert data["items"] == []
    assert Decimal(data["subtotal"]) == Decimal("0.00")
    assert uuid.UUID(data["session_id"])


def test_create_cart_inactive_store_returns_403_and_missing_store_returns_404(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    inactive_store = create_store(business=business, status="inactive")

    missing_response = client.post(_carts_url(business.id, uuid.uuid4()))
    assert missing_response.status_code == 404
    assert missing_response.json()["detail"] == "Store not found"

    inactive_response = client.post(_carts_url(business.id, inactive_store.id))
    assert inactive_response.status_code == 403
    assert inactive_response.json()["detail"] == "Store is not available for transactions"


def test_get_current_cart_success_and_not_found(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    created = client.post(_carts_url(business.id, store.id)).json()
    session_id = created["session_id"]

    ok = client.get(
        _current_cart_url(business.id, store.id),
        headers={"X-Cart-Session": session_id},
    )
    assert ok.status_code == 200
    assert ok.json()["id"] == created["id"]

    not_found = client.get(
        _current_cart_url(business.id, store.id),
        headers={"X-Cart-Session": str(uuid.uuid4())},
    )
    assert not_found.status_code == 404
    assert not_found.json()["detail"] == "Active cart not found"

    cart_row = db_session.query(Cart).filter(Cart.id == uuid.UUID(created["id"])).first()
    cart_row.status = "completed"
    db_session.commit()

    inactive_resp = client.get(
        _current_cart_url(business.id, store.id),
        headers={"X-Cart-Session": session_id},
    )
    assert inactive_resp.status_code == 404


def test_get_current_cart_invalid_or_missing_header_returns_422(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    url = _current_cart_url(business.id, store.id)

    assert client.get(url).status_code == 422
    assert (
        client.get(url, headers={"X-Cart-Session": "SESSION_UUID"}).status_code
        == 422
    )


def test_add_cart_item_creates_and_increments_quantity_and_subtotal(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant_1 = create_variant(
        product=product, sku="CART-1", price=Decimal("150.00"), status="active"
    )
    variant_2 = create_variant(
        product=product, sku="CART-2", price=Decimal("200.00"), status="active"
    )
    db_session.add_all(
        [
            Inventory(variant_id=variant_1.id, quantity_on_hand=10, reserved_quantity=2),
            Inventory(variant_id=variant_2.id, quantity_on_hand=5, reserved_quantity=0),
        ]
    )
    db_session.commit()

    cart = client.post(_carts_url(business.id, store.id)).json()
    headers = {"X-Cart-Session": cart["session_id"]}
    items_url = _cart_items_url(business.id, store.id)

    first = client.post(
        items_url,
        json={"variant_id": str(variant_1.id), "quantity": 2},
        headers=headers,
    )
    assert first.status_code == 200
    assert Decimal(first.json()["subtotal"]) == Decimal("300.00")

    # Adding the same variant increments quantity (2 + 3 = 5)
    increment = client.post(
        items_url,
        json={"variant_id": str(variant_1.id), "quantity": 3},
        headers=headers,
    )
    assert increment.status_code == 200
    assert len(increment.json()["items"]) == 1
    assert increment.json()["items"][0]["quantity"] == 5
    assert Decimal(increment.json()["items"][0]["line_total"]) == Decimal("750.00")

    # Adding a second variant updates subtotal (750 + 200 = 950)
    second = client.post(
        items_url,
        json={"variant_id": str(variant_2.id), "quantity": 1},
        headers=headers,
    )
    assert second.status_code == 200
    assert len(second.json()["items"]) == 2
    assert Decimal(second.json()["subtotal"]) == Decimal("950.00")


def test_add_cart_item_insufficient_stock_returns_400(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    no_stock_variant = create_variant(product=product, sku="NO-STK", status="active")
    low_stock_variant = create_variant(product=product, sku="LOW-STK", status="active")
    db_session.add(
        Inventory(variant_id=low_stock_variant.id, quantity_on_hand=5, reserved_quantity=3)
    )
    db_session.commit()

    cart = client.post(_carts_url(business.id, store.id)).json()
    headers = {"X-Cart-Session": cart["session_id"]}
    items_url = _cart_items_url(business.id, store.id)

    # No inventory row -> available = 0
    resp_none = client.post(
        items_url,
        json={"variant_id": str(no_stock_variant.id), "quantity": 1},
        headers=headers,
    )
    assert resp_none.status_code == 400
    assert resp_none.json()["detail"] == "Insufficient available stock"

    # Available = 5 - 3 = 2; requesting 3 fails
    resp_low = client.post(
        items_url,
        json={"variant_id": str(low_stock_variant.id), "quantity": 3},
        headers=headers,
    )
    assert resp_low.status_code == 400
    assert resp_low.json()["detail"] == "Insufficient available stock"


def test_add_cart_item_inactive_or_foreign_variant_returns_400(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    biz_a, _ = create_business_with_membership(user=owner, role="owner")
    store_a = create_store(business=biz_a)
    draft_prod = create_product(business=biz_a, store=store_a, status="draft")
    draft_var = create_variant(product=draft_prod, sku="DRAFT-V", status="active")

    biz_b, _ = create_business_with_membership(user=owner, role="owner")
    store_b = create_store(business=biz_b)
    foreign_prod = create_product(business=biz_b, store=store_b, status="active")
    foreign_var = create_variant(product=foreign_prod, sku="FOR-V", status="active")

    cart = client.post(_carts_url(biz_a.id, store_a.id)).json()
    headers = {"X-Cart-Session": cart["session_id"]}
    items_url = _cart_items_url(biz_a.id, store_a.id)

    for bad_variant_id in [uuid.uuid4(), draft_var.id, foreign_var.id]:
        response = client.post(
            items_url,
            json={"variant_id": str(bad_variant_id), "quantity": 1},
            headers=headers,
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Product variant not found or inactive"


def test_update_cart_item_success_and_error_cases(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="UPD-1", price=Decimal("100.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=5, reserved_quantity=1)
    )
    db_session.commit()

    cart = client.post(_carts_url(business.id, store.id)).json()
    headers = {"X-Cart-Session": cart["session_id"]}
    added = client.post(
        _cart_items_url(business.id, store.id),
        json={"variant_id": str(variant.id), "quantity": 1},
        headers=headers,
    ).json()
    item_id = uuid.UUID(added["items"][0]["id"])

    ok = client.patch(
        _cart_item_detail_url(business.id, store.id, item_id),
        json={"quantity": 4},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.json()["items"][0]["quantity"] == 4
    assert Decimal(ok.json()["subtotal"]) == Decimal("400.00")

    over_stock = client.patch(
        _cart_item_detail_url(business.id, store.id, item_id),
        json={"quantity": 5},
        headers=headers,
    )
    assert over_stock.status_code == 400
    assert over_stock.json()["detail"] == "Insufficient available stock"

    missing_item = client.patch(
        _cart_item_detail_url(business.id, store.id, uuid.uuid4()),
        json={"quantity": 2},
        headers=headers,
    )
    assert missing_item.status_code == 400
    assert missing_item.json()["detail"] == "Cart item not found"

    invalid_qty = client.patch(
        _cart_item_detail_url(business.id, store.id, item_id),
        json={"quantity": 0},
        headers=headers,
    )
    assert invalid_qty.status_code == 422


def test_delete_cart_item_success_and_not_found(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)
    product = create_product(business=business, store=store, status="active")
    variant = create_variant(
        product=product, sku="DEL-1", price=Decimal("250.00"), status="active"
    )
    db_session.add(
        Inventory(variant_id=variant.id, quantity_on_hand=10, reserved_quantity=0)
    )
    db_session.commit()

    cart = client.post(_carts_url(business.id, store.id)).json()
    headers = {"X-Cart-Session": cart["session_id"]}
    added = client.post(
        _cart_items_url(business.id, store.id),
        json={"variant_id": str(variant.id), "quantity": 2},
        headers=headers,
    ).json()
    item_id = uuid.UUID(added["items"][0]["id"])

    delete_resp = client.delete(
        _cart_item_detail_url(business.id, store.id, item_id),
        headers=headers,
    )
    assert delete_resp.status_code == 200
    assert delete_resp.json()["items"] == []
    assert Decimal(delete_resp.json()["subtotal"]) == Decimal("0.00")

    repeat_resp = client.delete(
        _cart_item_detail_url(business.id, store.id, item_id),
        headers=headers,
    )
    assert repeat_resp.status_code == 404
    assert repeat_resp.json()["detail"] == "Cart item not found"



def test_expired_cart_returns_410_and_marks_status_expired(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_store,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=business)

    created = client.post(_carts_url(business.id, store.id)).json()
    cart_row = db_session.query(Cart).filter(Cart.id == uuid.UUID(created["id"])).first()
    cart_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    headers = {"X-Cart-Session": created["session_id"]}

    expired_resp = client.get(
        _current_cart_url(business.id, store.id),
        headers=headers,
    )
    assert expired_resp.status_code == 410
    assert expired_resp.json()["detail"] == "Cart has expired"

    db_session.refresh(cart_row)
    assert cart_row.status == "expired"

    # Once marked expired, subsequent calls no longer find an active cart -> 404
    follow_up = client.post(
        _cart_items_url(business.id, store.id),
        json={"variant_id": str(uuid.uuid4()), "quantity": 1},
        headers=headers,
    )
    assert follow_up.status_code == 404
    assert follow_up.json()["detail"] == "Active cart not found"

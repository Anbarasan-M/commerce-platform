import uuid
from decimal import Decimal

from fastapi.testclient import TestClient


def _variants_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID
) -> str:

    return (
        f"/businesses/{business_id}"
        f"/stores/{store_id}"
        f"/products/{product_id}/variants"
    )


def _variant_detail_url(
    business_id: uuid.UUID,
    store_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID
) -> str:

    return f"{_variants_url(business_id, store_id, product_id)}/{variant_id}"

def test_create_variant_success(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):

    user = create_user()

    business, _ = create_business_with_membership(
        user=user,
        role="owner"
    )

    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    payload = {
        "name": "Medium",
        "sku": "MON-MD",
        "price": "499.00",
        "compare_at_price": "599.00",
        "attributes": {
            "size": "Medium",
            "pot": "Ceramic"
        }
    }

    response = client.post(
        _variants_url(business.id, store.id, product.id),
        json=payload,
        headers=auth_headers(user)
    )

    assert response.status_code == 201

    data = response.json()

    assert data["product_id"] == str(product.id)
    assert data["name"] == "Medium"
    assert data["sku"] == "MON-MD"
    assert Decimal(str(data["price"])) == Decimal("499.00")
    assert data["attributes"]["size"] == "Medium"
    assert data["status"] == "active"
    
    
def test_create_variant_duplicate_sku_returns_400(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    payload = {
        "name": "Small",
        "sku": "MON-SM",
        "price": "299.00"
    }

    first = client.post(
        _variants_url(business.id, store.id, product.id),
        json=payload,
        headers=auth_headers(user)
    )

    assert first.status_code == 201

    duplicate = client.post(
        _variants_url(business.id, store.id, product.id),
        json=payload,
        headers=auth_headers(user)
    )

    assert duplicate.status_code == 400
    assert duplicate.json()["detail"] == "Variant SKU already exists"
    

def test_create_variant_product_not_found_returns_404(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    response = client.post(
        _variants_url(business.id, store.id, uuid.uuid4()),
        json={
            "name": "Small",
            "sku": "MON-SM",
            "price": "299.00"
        },
        headers=auth_headers(user)
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Product not found"
    
    
def test_create_variant_unauthenticated_returns_401(client):

    response = client.post(
        _variants_url(
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4()
        ),
        json={
            "name": "Small",
            "sku": "MON-SM",
            "price": "299.00"
        }
    )

    assert response.status_code == 401
    

def test_create_variant_forbidden_for_staff(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):

    user = create_user()

    business, _ = create_business_with_membership(
        user=user,
        role="staff"
    )

    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    response = client.post(
        _variants_url(business.id, store.id, product.id),
        json={
            "name": "Small",
            "sku": "MON-SM",
            "price": "299.00"
        },
        headers=auth_headers(user)
    )

    assert response.status_code == 403
    
    
def test_list_product_variants_success(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    create_variant(
        product=product,
        name="Small",
        sku="MON-SM",
        price=Decimal("299.00")
    )

    create_variant(
        product=product,
        name="Medium",
        sku="MON-MD",
        price=Decimal("499.00")
    )

    response = client.get(
        _variants_url(business.id, store.id, product.id),
        headers=auth_headers(user)
    )

    assert response.status_code == 200

    data = response.json()

    assert len(data) == 2

    assert {item["sku"] for item in data} == {
        "MON-SM",
        "MON-MD"
    }
    
    
def test_list_variants_excludes_inactive(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    create_variant(
        product=product,
        sku="MON-SM",
        status="active"
    )

    create_variant(
        product=product,
        sku="MON-LG",
        status="inactive"
    )

    response = client.get(
        _variants_url(business.id, store.id, product.id),
        headers=auth_headers(user)
    )

    assert response.status_code == 200

    data = response.json()

    assert len(data) == 1
    assert data[0]["sku"] == "MON-SM"
    
    
def test_get_variant_success(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    variant = create_variant(
        product=product,
        name="Large",
        sku="MON-LG"
    )

    response = client.get(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            variant.id
        ),
        headers=auth_headers(user)
    )

    assert response.status_code == 200
    assert response.json()["id"] == str(variant.id)
    assert response.json()["sku"] == "MON-LG"
    
    
def test_get_variant_not_found(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    response = client.get(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            uuid.uuid4()
        ),
        headers=auth_headers(user)
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Product variant not found"
    
    
def test_update_variant_price(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    variant = create_variant(
        product=product,
        price=Decimal("499.00")
    )

    response = client.patch(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            variant.id
        ),
        json={
            "price": "449.00"
        },
        headers=auth_headers(user)
    )

    assert response.status_code == 200

    assert Decimal(
        str(response.json()["price"])
    ) == Decimal("449.00")
    
    
def test_update_variant_duplicate_sku_returns_400(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    create_variant(
        product=product,
        sku="MON-SM"
    )

    second_variant = create_variant(
        product=product,
        sku="MON-MD"
    )

    response = client.patch(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            second_variant.id
        ),
        json={
            "sku": "MON-SM"
        },
        headers=auth_headers(user)
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Variant SKU already exists"
    
    
def test_update_variant_invalid_compare_at_price(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    variant = create_variant(
        product=product,
        price=Decimal("499.00")
    )

    response = client.patch(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            variant.id
        ),
        json={
            "compare_at_price": "399.00"
        },
        headers=auth_headers(user)
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Compare-at price must be greater than or equal to selling price"
    )
    
    
def test_delete_variant_success(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    variant = create_variant(product=product)

    response = client.delete(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            variant.id
        ),
        headers=auth_headers(user)
    )

    assert response.status_code == 204

    # A deleted variant should no longer be retrievable.
    get_response = client.get(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            variant.id
        ),
        headers=auth_headers(user)
    )

    assert get_response.status_code == 404
    
    
def test_delete_variant_not_found(
    client,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_store,
    create_product,
):

    user = create_user()

    business, _ = create_business_with_membership(user=user)
    store = create_store(business=business)

    product = create_product(
        business=business,
        store=store
    )

    response = client.delete(
        _variant_detail_url(
            business.id,
            store.id,
            product.id,
            uuid.uuid4()
        ),
        headers=auth_headers(user)
    )

    assert response.status_code == 404

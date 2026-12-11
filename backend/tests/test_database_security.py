from fastapi.testclient import TestClient

from app.core.config import settings
from app.database.database import engine as app_engine


def test_database_engine_echo_defaults_to_false():
    assert settings.DB_ECHO is False
    assert app_engine.echo is False


def test_product_and_customer_search_escapes_wildcards_and_blocks_sqli(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    auth_headers,
):
    owner = create_user(email="dbsec@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    store = create_store(business=biz)
    headers = auth_headers(owner)

    create_product(
        business=biz,
        store=store,
        name="100% Cotton Shirt",
        slug="cotton-100",
        status="active",
    )
    create_product(
        business=biz,
        store=store,
        name="Plain Shirt",
        slug="plain-shirt",
        status="active",
    )

    # '%' must be treated literally, not as a wildcard matching "Plain Shirt"
    resp_pct = client.get(
        f"/businesses/{biz.id}/stores/{store.id}/products",
        params={"search": "100%"},
        headers=headers,
    )
    assert resp_pct.status_code == 200
    names = [item["name"] for item in resp_pct.json()["items"]]
    assert names == ["100% Cotton Shirt"]

    # SQL injection payload in product search is safely parameterized
    resp_sqli = client.get(
        f"/businesses/{biz.id}/stores/{store.id}/products",
        params={"search": "' OR '1'='1"},
        headers=headers,
    )
    assert resp_sqli.status_code == 200
    assert resp_sqli.json()["items"] == []

    # Customer search escapes '_' wildcard
    client.post(
        f"/businesses/{biz.id}/customers",
        json={
            "first_name": "Alice_Exact",
            "last_name": "User",
            "email": "alice_exact@example.com",
        },
        headers=headers,
    )
    client.post(
        f"/businesses/{biz.id}/customers",
        json={
            "first_name": "AliceXExact",
            "last_name": "User",
            "email": "alicexact@example.com",
        },
        headers=headers,
    )

    cust_resp = client.get(
        f"/businesses/{biz.id}/customers",
        params={"search": "Alice_Exact"},
        headers=headers,
    )
    assert cust_resp.status_code == 200
    emails = [c["email"] for c in cust_resp.json()]
    assert emails == ["alice_exact@example.com"]


def test_sensitive_fields_not_exposed_in_user_or_auth_responses(
    client: TestClient,
    create_user,
    auth_headers,
):
    reg_resp = client.post(
        "/auth/register",
        json={
            "first_name": "Sec",
            "email": "nosecret@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg_resp.status_code == 201
    assert "password_hash" not in reg_resp.json()
    assert "password" not in reg_resp.json()

    user = create_user(email="me_nosecret@example.com")
    me_resp = client.get("/auth/me", headers=auth_headers(user))
    assert me_resp.status_code == 200
    assert "password_hash" not in me_resp.json()

import uuid

from fastapi.testclient import TestClient


def _customers_url(business_id: uuid.UUID) -> str:
    return f"/businesses/{business_id}/customers"


def _customer_detail_url(business_id: uuid.UUID, customer_id: uuid.UUID) -> str:
    return f"{_customers_url(business_id)}/{customer_id}"


def test_create_customer_success_as_owner_normalizes_email(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    response = client.post(
        _customers_url(business.id),
        json={
            "first_name": "Aarav",
            "last_name": "Sharma",
            "email": "Aarav.Sharma@Example.com",
            "phone": "+919876543210",
        },
        headers=auth_headers(owner),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["business_id"] == str(business.id)
    assert data["first_name"] == "Aarav"
    assert data["last_name"] == "Sharma"
    assert data["email"] == "aarav.sharma@example.com"
    assert data["phone"] == "+919876543210"
    assert data["status"] == "active"


def test_create_customer_without_email_or_phone_as_admin(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    admin = create_user()
    business, _ = create_business_with_membership(user=admin, role="admin")

    response = client.post(
        _customers_url(business.id),
        json={"first_name": "Walk", "last_name": "In"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["email"] is None
    assert data["phone"] is None


def test_create_customer_duplicate_email_in_same_business_returns_409(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    create_customer(business=business, email="dup@example.com")

    response = client.post(
        _customers_url(business.id),
        json={
            "first_name": "Another",
            "last_name": "Person",
            "email": "DUP@example.com",
        },
        headers=auth_headers(owner),
    )

    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "Could not create customer. Check whether the email already exists."
    )


def test_create_customer_same_email_in_different_business_succeeds(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    biz_a, _ = create_business_with_membership(user=owner, role="owner")
    biz_b, _ = create_business_with_membership(user=owner, role="owner")
    create_customer(business=biz_a, email="shared@example.com")

    response = client.post(
        _customers_url(biz_b.id),
        json={
            "first_name": "Shared",
            "last_name": "Customer",
            "email": "shared@example.com",
        },
        headers=auth_headers(owner),
    )

    assert response.status_code == 201


def test_create_customer_forbidden_for_staff_and_non_member(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    staff = create_user()
    outsider = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    payload = {"first_name": "Test", "last_name": "User"}

    staff_resp = client.post(
        _customers_url(business.id), json=payload, headers=auth_headers(staff)
    )
    assert staff_resp.status_code == 403
    assert staff_resp.json()["detail"] == "Insufficient permissions"

    outsider_resp = client.post(
        _customers_url(business.id), json=payload, headers=auth_headers(outsider)
    )
    assert outsider_resp.status_code == 403


def test_create_customer_unauthenticated_and_validation_errors(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    unauth = client.post(
        _customers_url(business.id),
        json={"first_name": "Test", "last_name": "User"},
    )
    assert unauth.status_code == 401

    invalid = client.post(
        _customers_url(business.id),
        json={"first_name": "", "last_name": "User", "email": "not-an-email"},
        headers=auth_headers(owner),
    )
    assert invalid.status_code == 422


def test_list_customers_scoped_to_business_as_staff(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    staff = create_user()
    biz_a, _ = create_business_with_membership(user=staff, role="staff")
    biz_b, _ = create_business_with_membership(user=staff, role="owner")

    c1 = create_customer(business=biz_a, first_name="Alpha", email="a@example.com")
    create_customer(business=biz_b, first_name="Foreign", email="b@example.com")

    response = client.get(_customers_url(biz_a.id), headers=auth_headers(staff))

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["id"] == str(c1.id)


def test_list_customers_search_across_fields(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")

    create_customer(
        business=business,
        first_name="Priya",
        last_name="Nair",
        email="priya@shop.com",
        phone="9990001111",
    )
    create_customer(
        business=business,
        first_name="Rohan",
        last_name="Verma",
        email="rohan@shop.com",
        phone="8887776666",
    )

    by_name = client.get(
        _customers_url(business.id),
        params={"search": "  PRIYA  "},
        headers=auth_headers(owner),
    )
    assert by_name.status_code == 200
    assert [c["first_name"] for c in by_name.json()] == ["Priya"]

    by_phone = client.get(
        _customers_url(business.id),
        params={"search": "888777"},
        headers=auth_headers(owner),
    )
    assert by_phone.status_code == 200
    assert [c["first_name"] for c in by_phone.json()] == ["Rohan"]


def test_list_customers_pagination_and_invalid_bounds(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    for idx in range(5):
        create_customer(business=business, first_name=f"Cust{idx}")

    page_resp = client.get(
        _customers_url(business.id),
        params={"skip": 1, "limit": 2},
        headers=auth_headers(owner),
    )
    assert page_resp.status_code == 200
    assert len(page_resp.json()) == 2

    bad_limit = client.get(
        _customers_url(business.id),
        params={"limit": 101},
        headers=auth_headers(owner),
    )
    assert bad_limit.status_code == 422


def test_get_customer_by_id_success_and_not_found(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    staff = create_user()
    biz_a, _ = create_business_with_membership(user=staff, role="staff")
    biz_b, _ = create_business_with_membership(user=staff, role="owner")

    cust_a = create_customer(business=biz_a, first_name="Meera")
    cust_b = create_customer(business=biz_b, first_name="Other")

    ok = client.get(
        _customer_detail_url(biz_a.id, cust_a.id),
        headers=auth_headers(staff),
    )
    assert ok.status_code == 200
    assert ok.json()["id"] == str(cust_a.id)

    for missing_id in [uuid.uuid4(), cust_b.id]:
        not_found = client.get(
            _customer_detail_url(biz_a.id, missing_id),
            headers=auth_headers(staff),
        )
        assert not_found.status_code == 404
        assert not_found.json()["detail"] == "Customer not found"


def test_update_customer_success_as_admin(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    admin = create_user()
    business, _ = create_business_with_membership(user=admin, role="admin")
    customer = create_customer(
        business=business,
        first_name="Old",
        last_name="Name",
        email="old@example.com",
    )

    response = client.patch(
        _customer_detail_url(business.id, customer.id),
        json={
            "first_name": "New",
            "email": "NEW@Example.com",
            "phone": "+911234567890",
            "status": "inactive",
        },
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["first_name"] == "New"
    assert data["last_name"] == "Name"
    assert data["email"] == "new@example.com"
    assert data["phone"] == "+911234567890"
    assert data["status"] == "inactive"


def test_update_customer_invalid_status_or_missing_returns_400(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    customer = create_customer(business=business)

    bad_status = client.patch(
        _customer_detail_url(business.id, customer.id),
        json={"status": "archived"},
        headers=auth_headers(owner),
    )
    assert bad_status.status_code == 400
    assert bad_status.json()["detail"] == "Invalid customer status"

    missing = client.patch(
        _customer_detail_url(business.id, uuid.uuid4()),
        json={"first_name": "Ghost"},
        headers=auth_headers(owner),
    )
    assert missing.status_code == 400
    assert missing.json()["detail"] == "Customer not found"


def test_update_customer_forbidden_for_staff(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    customer = create_customer(business=business)

    response = client.patch(
        _customer_detail_url(business.id, customer.id),
        json={"first_name": "Denied"},
        headers=auth_headers(staff),
    )
    assert response.status_code == 403


def test_deactivate_customer_success_and_not_found(
    client: TestClient,
    db_session,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    owner = create_user()
    business, _ = create_business_with_membership(user=owner, role="owner")
    customer = create_customer(business=business)

    response = client.delete(
        _customer_detail_url(business.id, customer.id),
        headers=auth_headers(owner),
    )
    assert response.status_code == 200
    assert response.json() == {"message": "Customer deactivated successfully"}

    db_session.refresh(customer)
    assert customer.status == "inactive"

    missing = client.delete(
        _customer_detail_url(business.id, uuid.uuid4()),
        headers=auth_headers(owner),
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Customer not found"


def test_deactivate_customer_forbidden_for_staff_and_unauthenticated(
    client: TestClient,
    create_user,
    auth_headers,
    create_business_with_membership,
    create_customer,
):
    staff = create_user()
    business, _ = create_business_with_membership(user=staff, role="staff")
    customer = create_customer(business=business)
    url = _customer_detail_url(business.id, customer.id)

    assert client.delete(url).status_code == 401
    assert client.delete(url, headers=auth_headers(staff)).status_code == 403

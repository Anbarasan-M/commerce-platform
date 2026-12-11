from decimal import Decimal
import uuid

from fastapi.testclient import TestClient


def test_list_businesses_excludes_inactive_membership_and_inactive_business(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    user = create_user(email="bizlist@example.com")
    active_biz, _ = create_business_with_membership(
        user=user, role="owner", name="Active Biz"
    )
    inactive_member_biz, inactive_membership = create_business_with_membership(
        user=user, role="admin", name="Suspended Member Biz"
    )
    inactive_member_biz_id = inactive_member_biz.id
    inactive_membership.status = "inactive"

    deactivated_biz, _ = create_business_with_membership(
        user=user, role="owner", name="Deactivated Biz"
    )
    deactivated_biz.status = "inactive"
    db_session.commit()

    resp = client.get("/businesses/", headers=auth_headers(user))
    assert resp.status_code == 200
    returned_ids = {item["id"] for item in resp.json()}

    assert str(active_biz.id) in returned_ids
    assert str(inactive_member_biz_id) not in returned_ids
    assert str(deactivated_biz.id) not in returned_ids


def test_inactive_membership_and_inactive_business_blocked_403(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    user = create_user(email="blocked@example.com")
    biz_a, membership_a = create_business_with_membership(user=user, role="owner")
    membership_a.status = "inactive"

    biz_b, _ = create_business_with_membership(user=user, role="owner")
    biz_b.status = "inactive"
    db_session.commit()

    assert (
        client.get(f"/businesses/{biz_a.id}", headers=auth_headers(user)).status_code
        == 403
    )
    assert (
        client.get(f"/businesses/{biz_b.id}", headers=auth_headers(user)).status_code
        == 403
    )


def test_cross_tenant_isolation_blocks_non_member_access(
    client: TestClient,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    owner_a = create_user(email="ownera@example.com")
    owner_b = create_user(email="ownerb@example.com")
    create_business_with_membership(user=owner_a, role="owner")
    biz_b, _ = create_business_with_membership(user=owner_b, role="owner")

    headers_a = auth_headers(owner_a)
    for method, path in [
        ("GET", f"/businesses/{biz_b.id}"),
        ("GET", f"/businesses/{biz_b.id}/orders"),
        ("GET", f"/businesses/{biz_b.id}/payments"),
        ("GET", f"/businesses/{biz_b.id}/refunds"),
        ("GET", f"/businesses/{biz_b.id}/customers"),
    ]:
        resp = client.request(method, path, headers=headers_a)
        assert resp.status_code == 403, f"Expected 403 for {method} {path}"


def test_role_based_permissions_enforced_across_sensitive_endpoints(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_store,
    create_product,
    create_variant,
    auth_headers,
):
    owner = create_user(email="rbac_owner@example.com")
    admin = create_user(email="rbac_admin@example.com")
    staff = create_user(email="rbac_staff@example.com")

    biz, _ = create_business_with_membership(user=owner, role="owner")
    from app.models.business_membership import BusinessMembership

    # Add admin and staff memberships on the same business
    store = create_store(business=biz)
    product = create_product(business=biz, store=store, status="active")
    variant = create_variant(product=product, sku="RBAC-1", price=Decimal("100.00"))

    # Create memberships directly via db_session attached to owner's session
    from sqlalchemy.orm import object_session

    sess = object_session(biz)
    sess.add_all(
        [
            BusinessMembership(
                user_id=admin.id, business_id=biz.id, role="admin", status="active"
            ),
            BusinessMembership(
                user_id=staff.id, business_id=biz.id, role="staff", status="active"
            ),
        ]
    )
    sess.commit()

    staff_headers = auth_headers(staff)
    admin_headers = auth_headers(admin)

    # Staff cannot create products (owner/admin only)
    assert (
        client.post(
            f"/businesses/{biz.id}/stores/{store.id}/products",
            json={"name": "Blocked", "slug": "blocked-prod"},
            headers=staff_headers,
        ).status_code
        == 403
    )

    # Staff cannot adjust inventory (owner/admin only)
    assert (
        client.post(
            f"/businesses/{biz.id}/stores/{store.id}/products/{product.id}/variants/{variant.id}/inventory/adjustments",
            json={"quantity_change": 5, "reason": "restock"},
            headers=staff_headers,
        ).status_code
        == 403
    )

    # Staff cannot create customers (owner/admin only)
    assert (
        client.post(
            f"/businesses/{biz.id}/customers",
            json={"first_name": "Cust", "last_name": "Omer", "email": "cust@example.com"},
            headers=staff_headers,
        ).status_code
        == 403
    )

    # Staff cannot initiate refunds (owner/admin only)
    assert (
        client.post(
            f"/businesses/{biz.id}/payments/{uuid.uuid4()}/refunds",
            json={"reason": "test", "speed_requested": "normal"},
            headers=staff_headers,
        ).status_code
        == 403
    )

    # Admin cannot deactivate business (owner only)
    assert (
        client.delete(f"/businesses/{biz.id}", headers=admin_headers).status_code
        == 403
    )

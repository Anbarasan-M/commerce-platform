from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import threading
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select, text

from app.core.config import settings
from app.models.business import Business
from app.models.cart import Cart
from app.models.order import Order
from app.models.reconciliation_log import ReconciliationLog
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.user import User
from app.models.user_role import UserRole
from app.services.ledger_service import get_seller_balance, post_ledger_entry
from app.services.settlement_audit_worker import (
    calculate_settlement_audit_retry_delay,
    process_pending_settlement_audit_outbox,
    recover_expired_settlement_audit_leases,
    renew_settlement_audit_lease,
    sanitize_audit_payload,
    sanitize_audit_text,
)
from app.services.settlement_service import (
    SettlementStateError,
    approve_seller_settlement,
    create_seller_settlement,
    fail_seller_settlement,
    mark_seller_settlement_paid,
    record_settlement_correction_adjustment,
)
from tests.pg_isolation import ephemeral_pg_session_factory


def _seed_ledger_earnings(
    db,
    *,
    business_id: uuid.UUID,
    gross: Decimal = Decimal("1000.00"),
    shipping: Decimal = Decimal("50.00"),
    commission: Decimal = Decimal("-100.00"),
    gw_fee: Decimal = Decimal("-20.00"),
    currency: str = "INR",
    tag: str | None = None,
) -> dict[str, SellerLedgerEntry]:
    src = uuid.uuid4()
    suffix = tag or src.hex[:6]
    entries: dict[str, SellerLedgerEntry] = {}
    for key, entry_type, amt in (
        ("gross", "gross_earning", gross),
        ("shipping", "shipping_earning", shipping),
        ("commission", "marketplace_commission", commission),
        ("gw_fee", "gateway_fee", gw_fee),
    ):
        if amt != Decimal("0.00"):
            row, _ = post_ledger_entry(
                db,
                business_id=business_id,
                entry_type=entry_type,
                amount=amt,
                currency=currency,
                source_type="seller_order",
                source_id=src,
                description=f"{entry_type} {suffix}",
            )
            entries[key] = row
    db.commit()
    return entries


def _seed_pg_users_and_sellers(db) -> dict:
    uid = uuid.uuid4().hex[:8]
    admin = User(
        first_name="Adm",
        last_name="5C",
        email=f"adm5c-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    seller_a = User(
        first_name="SelA",
        last_name="5C",
        email=f"sela5c-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    seller_b = User(
        first_name="SelB",
        last_name="5C",
        email=f"selb5c-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    db.add_all([admin, seller_a, seller_b])
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
    biz_a = Business(
        name=f"BizA-{uid}",
        slug=f"biza-{uid}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    biz_b = Business(
        name=f"BizB-{uid}",
        slug=f"bizb-{uid}",
        business_type="retail",
        currency="INR",
        status="active",
        approval_status="approved",
    )
    db.add_all([biz_a, biz_b])
    db.commit()
    for obj in (admin, seller_a, seller_b, biz_a, biz_b):
        db.refresh(obj)
    return {
        "uid": uid,
        "admin": admin,
        "seller_a": seller_a,
        "seller_b": seller_b,
        "biz_a": biz_a,
        "biz_b": biz_b,
    }


def test_admin_and_seller_settlement_rbac_and_input_validation(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    auth_headers,
):
    admin = create_marketplace_admin(email="adm_rbac_5c@example.com")
    inactive_admin = create_marketplace_admin(email="inact_rbac_5c@example.com")
    inactive_admin.is_active = False
    customer = create_user(email="cust_rbac_5c@example.com")
    seller_a_user = create_user(email="sela_rbac_5c@example.com")
    seller_b_user = create_user(email="selb_rbac_5c@example.com")
    biz_a, _ = create_business_with_membership(
        user=seller_a_user, role="owner", name="Seller A RBAC"
    )
    biz_b, _ = create_business_with_membership(
        user=seller_b_user, role="owner", name="Seller B RBAC"
    )
    db_session.commit()

    random_id = str(uuid.uuid4())
    admin_calls = [
        ("POST", "/admin/settlements/preview", {"business_id": str(biz_a.id)}),
        ("GET", "/admin/settlements", None),
        ("GET", f"/admin/settlements/{random_id}", None),
        (
            "POST",
            "/admin/settlements",
            {"business_id": str(biz_a.id), "idempotency_key": "k-1"},
        ),
        ("POST", f"/admin/settlements/{random_id}/approve", {}),
        ("POST", f"/admin/settlements/{random_id}/fail", {"reason": "Bank down"}),
        (
            "POST",
            f"/admin/settlements/{random_id}/pay",
            {"payout_method": "neft", "payout_reference": "UTR-1"},
        ),
        (
            "POST",
            f"/admin/settlements/{random_id}/reverse",
            {"reason": "Wrong bank", "confirm_reversal": True},
        ),
        (
            "POST",
            f"/admin/settlements/businesses/{biz_a.id}/adjustments",
            {
                "amount": "10.00",
                "currency": "INR",
                "description": "Bonus",
                "confirm_adjustment": True,
            },
        ),
    ]

    for method, path, body in admin_calls:
        # Unauthenticated -> 401
        r_unauth = client.request(method, path, json=body)
        assert r_unauth.status_code == 401, f"{method} {path}"
        # Customer / seller / inactive admin -> 403
        for actor in (customer, seller_a_user, inactive_admin):
            r_forbidden = client.request(
                method, path, json=body, headers=auth_headers(actor)
            )
            assert r_forbidden.status_code == 403, f"{method} {path} for {actor.email}"

    assert client.get("/monitoring/settlement-audit").status_code == 401
    assert (
        client.get(
            "/monitoring/settlement-audit", headers=auth_headers(customer)
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/monitoring/settlement-audit", headers=auth_headers(seller_a_user)
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/monitoring/settlement-audit", headers=auth_headers(inactive_admin)
        ).status_code
        in (401, 403)
    )

    # Server-derived actor & extra-forbid enforcement
    adm_hdrs = auth_headers(admin)
    r_spoof_create = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz_a.id),
            "idempotency_key": "spoof-1",
            "created_by_user_id": str(customer.id),
            "status": "paid",
        },
        headers=adm_hdrs,
    )
    assert r_spoof_create.status_code == 422

    r_spoof_pay = client.post(
        f"/admin/settlements/{random_id}/pay",
        json={
            "payout_method": "neft",
            "payout_reference": "UTR-2",
            "paid_by_user_id": str(customer.id),
        },
        headers=adm_hdrs,
    )
    assert r_spoof_pay.status_code == 422

    # Missing explicit confirmations must return 422
    r_rev_unconfirmed = client.post(
        f"/admin/settlements/{random_id}/reverse",
        json={"reason": "Typo", "confirm_reversal": False},
        headers=adm_hdrs,
    )
    assert r_rev_unconfirmed.status_code == 422

    r_adj_unconfirmed = client.post(
        f"/admin/settlements/businesses/{biz_a.id}/adjustments",
        json={
            "amount": "25.00",
            "currency": "INR",
            "description": "Promo credit",
            "confirm_adjustment": False,
        },
        headers=adm_hdrs,
    )
    assert r_adj_unconfirmed.status_code == 422

    # Invalid query filters -> 400
    now = datetime.now(timezone.utc)
    r_bad_dates = client.get(
        "/admin/settlements",
        params={
            "created_from": now.isoformat(),
            "created_to": (now - timedelta(days=1)).isoformat(),
        },
        headers=adm_hdrs,
    )
    assert r_bad_dates.status_code == 400

    r_bad_status = client.get(
        "/admin/settlements",
        params={"status": "bogus"},
        headers=adm_hdrs,
    )
    assert r_bad_status.status_code == 400

    # Seller endpoint RBAC: cross-business blocked (403), admin without membership blocked (403), unauth blocked (401)
    for path in (
        f"/businesses/{biz_b.id}/settlements",
        f"/businesses/{biz_b.id}/settlements/{random_id}",
        f"/businesses/{biz_b.id}/ledger",
    ):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=auth_headers(seller_a_user)).status_code == 403
        assert client.get(path, headers=adm_hdrs).status_code == 403

    # Seller paths are strictly read-only (POST -> 405)
    assert (
        client.post(
            f"/businesses/{biz_a.id}/settlements",
            json={},
            headers=auth_headers(seller_a_user),
        ).status_code
        == 405
    )


def test_admin_settlement_full_api_lifecycle_idempotency_and_privacy(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    auth_headers,
):
    admin = create_marketplace_admin(email="adm_life_5c@example.com")
    seller_a = create_user(email="sela_life_5c@example.com")
    seller_b = create_user(email="selb_life_5c@example.com")
    biz_a, _ = create_business_with_membership(
        user=seller_a, role="owner", name="Lifecycle Seller A"
    )
    biz_b, _ = create_business_with_membership(
        user=seller_b, role="owner", name="Lifecycle Seller B"
    )
    _seed_ledger_earnings(db_session, business_id=biz_a.id, tag="ord1")
    _seed_ledger_earnings(
        db_session,
        business_id=biz_b.id,
        gross=Decimal("400.00"),
        shipping=Decimal("0.00"),
        commission=Decimal("-40.00"),
        gw_fee=Decimal("0.00"),
        tag="ordb",
    )

    adm_hdrs = auth_headers(admin)
    sela_hdrs = auth_headers(seller_a)
    selb_hdrs = auth_headers(seller_b)

    # 1. Preview returns net 930.00 without persisting settlement rows
    r_prev = client.post(
        "/admin/settlements/preview",
        json={"business_id": str(biz_a.id)},
        headers=adm_hdrs,
    )
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["can_settle"] is True
    assert Decimal(prev_data["proposed_settlement_amount"]) == Decimal("930.00")
    assert len(prev_data["eligible_ledger_entries"]) == 4

    # 2. Fail-first cycle: Create (201) -> Replay (200) -> Conflict (409) -> Fail (200)
    r_create_1 = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz_a.id),
            "idempotency_key": "batch-a-1",
            "notes": "Internal admin note secret token=tok_123",
        },
        headers=adm_hdrs,
    )
    assert r_create_1.status_code == 201
    s1 = r_create_1.json()
    assert s1["status"] == "pending"
    assert Decimal(s1["net_payout_amount"]) == Decimal("930.00")
    assert s1["created_by_user_id"] == str(admin.id)

    r_replay = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz_a.id),
            "idempotency_key": "batch-a-1",
            "notes": "Internal admin note secret token=tok_123",
        },
        headers=adm_hdrs,
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["id"] == s1["id"]

    r_conflict = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz_a.id),
            "idempotency_key": "batch-a-1",
            "notes": "Different notes",
        },
        headers=adm_hdrs,
    )
    assert r_conflict.status_code == 409

    # Fail with blank reason -> 422
    assert (
        client.post(
            f"/admin/settlements/{s1['id']}/fail",
            json={"reason": "   "},
            headers=adm_hdrs,
        ).status_code
        == 422
    )

    r_fail = client.post(
        f"/admin/settlements/{s1['id']}/fail",
        json={
            "reason": "NEFT IFSC rejected",
            "expected_version": s1["version"],
            "idempotency_key": "fail-1",
        },
        headers=adm_hdrs,
    )
    assert r_fail.status_code == 200
    assert r_fail.json()["status"] == "failed"
    assert r_fail.json()["failure_reason"] == "NEFT IFSC rejected"

    # Cannot pay failed settlement -> 409
    r_pay_failed = client.post(
        f"/admin/settlements/{s1['id']}/pay",
        json={"payout_method": "neft", "payout_reference": "UTR-NOPE"},
        headers=adm_hdrs,
    )
    assert r_pay_failed.status_code == 409

    # 3. Seller B settlement approved & paid with UTR -> duplicate UTR blocked for Seller A
    r_b = client.post(
        "/admin/settlements",
        json={"business_id": str(biz_b.id), "idempotency_key": "batch-b-1"},
        headers=adm_hdrs,
    )
    assert r_b.status_code == 201
    sb = r_b.json()
    assert (
        client.post(
            f"/admin/settlements/{sb['id']}/approve",
            json={"idempotency_key": "app-b-1"},
            headers=adm_hdrs,
        ).status_code
        == 200
    )
    r_b_pay = client.post(
        f"/admin/settlements/{sb['id']}/pay",
        json={
            "payout_method": "neft",
            "payout_reference": "  utr-shared-5c ",
            "idempotency_key": "pay-b-1",
        },
        headers=adm_hdrs,
    )
    assert r_b_pay.status_code == 200
    assert r_b_pay.json()["payout_reference"] == "UTR-SHARED-5C"

    # 4. Seller A creates replacement batch after failed release -> Approve -> Pay -> Reverse
    r_a2 = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz_a.id),
            "idempotency_key": "batch-a-2",
            "notes": "Sensitive bank audit note",
        },
        headers=adm_hdrs,
    )
    assert r_a2.status_code == 201
    s2 = r_a2.json()

    # Cannot pay pending batch -> 409
    assert (
        client.post(
            f"/admin/settlements/{s2['id']}/pay",
            json={"payout_method": "neft", "payout_reference": "UTR-EARLY"},
            headers=adm_hdrs,
        ).status_code
        == 409
    )

    # Approve -> stale expected_version check -> idempotent replay
    r_app = client.post(
        f"/admin/settlements/{s2['id']}/approve",
        json={"expected_version": 1, "idempotency_key": "app-a2"},
        headers=adm_hdrs,
    )
    assert r_app.status_code == 200
    assert r_app.json()["version"] == 2
    assert (
        client.post(
            f"/admin/settlements/{s2['id']}/approve",
            json={"expected_version": 1, "idempotency_key": "app-a2"},
            headers=adm_hdrs,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/admin/settlements/{s2['id']}/approve",
            json={"expected_version": 1, "idempotency_key": "app-other"},
            headers=adm_hdrs,
        ).status_code
        == 409
    )

    # Duplicate normalized UTR across sellers blocked with 409
    r_dup_utr = client.post(
        f"/admin/settlements/{s2['id']}/pay",
        json={"payout_method": "neft", "payout_reference": "UTR-SHARED-5C"},
        headers=adm_hdrs,
    )
    assert r_dup_utr.status_code == 409

    r_pay_ok = client.post(
        f"/admin/settlements/{s2['id']}/pay",
        json={
            "payout_method": "imps",
            "payout_reference": "utr-a-unique-1",
            "idempotency_key": "pay-a2",
            "notes": "Private bank UTR operator info",
        },
        headers=adm_hdrs,
    )
    assert r_pay_ok.status_code == 200
    assert r_pay_ok.json()["status"] == "paid"
    assert r_pay_ok.json()["payout_reference"] == "UTR-A-UNIQUE-1"

    # Admin detail shows items & audit events
    r_det = client.get(f"/admin/settlements/{s2['id']}", headers=adm_hdrs)
    assert r_det.status_code == 200
    det = r_det.json()
    assert len(det["items"]) == 4
    assert len(det["audit_events"]) >= 3

    # Admin list filters
    r_list = client.get(
        "/admin/settlements",
        params={"business_id": str(biz_a.id), "status": "paid"},
        headers=adm_hdrs,
    )
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1

    # Reverse paid settlement idempotently with confirmation
    r_rev1 = client.post(
        f"/admin/settlements/{s2['id']}/reverse",
        json={
            "reason": "NEFT bounced next day",
            "confirm_reversal": True,
            "idempotency_key": "rev-a2",
        },
        headers=adm_hdrs,
    )
    assert r_rev1.status_code == 200
    assert Decimal(r_rev1.json()["amount"]) == Decimal("930.00")

    r_rev2 = client.post(
        f"/admin/settlements/{s2['id']}/reverse",
        json={
            "reason": "NEFT bounced next day",
            "confirm_reversal": True,
            "idempotency_key": "rev-a2-retry",
        },
        headers=adm_hdrs,
    )
    assert r_rev2.status_code == 200
    assert r_rev2.json()["id"] == r_rev1.json()["id"]

    # Manual admin adjustment: 201 create -> 200 replay -> 409 conflict -> 422 invalid currency/zero
    r_adj1 = client.post(
        f"/admin/settlements/businesses/{biz_a.id}/adjustments",
        json={
            "amount": "-30.00",
            "currency": "INR",
            "description": "Chargeback fee",
            "confirm_adjustment": True,
            "idempotency_key": "adj-a-1",
        },
        headers=adm_hdrs,
    )
    assert r_adj1.status_code == 201
    r_adj_replay = client.post(
        f"/admin/settlements/businesses/{biz_a.id}/adjustments",
        json={
            "amount": "-30.00",
            "currency": "INR",
            "description": "Chargeback fee",
            "confirm_adjustment": True,
            "idempotency_key": "adj-a-1",
        },
        headers=adm_hdrs,
    )
    assert r_adj_replay.status_code == 200
    assert r_adj_replay.json()["id"] == r_adj1.json()["id"]
    assert (
        client.post(
            f"/admin/settlements/businesses/{biz_a.id}/adjustments",
            json={
                "amount": "-50.00",
                "currency": "INR",
                "description": "Chargeback fee",
                "confirm_adjustment": True,
                "idempotency_key": "adj-a-1",
            },
            headers=adm_hdrs,
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/admin/settlements/businesses/{biz_a.id}/adjustments",
            json={
                "amount": "10.00",
                "currency": "USD",
                "description": "Wrong currency",
                "confirm_adjustment": True,
            },
            headers=adm_hdrs,
        ).status_code
        == 422
    )

    # 5. Seller privacy-filtered read endpoints & cross-seller isolation on settlement_id
    r_sel_list = client.get(
        f"/businesses/{biz_a.id}/settlements", headers=sela_hdrs
    )
    assert r_sel_list.status_code == 200
    sel_items = r_sel_list.json()["items"]
    assert len(sel_items) == 2
    forbidden_keys = {
        "notes",
        "failure_reason",
        "idempotency_key",
        "is_legacy",
        "created_by_user_id",
        "approved_by_user_id",
        "paid_by_user_id",
        "failed_by_user_id",
        "audit_events",
    }
    for row in sel_items:
        assert forbidden_keys.isdisjoint(row.keys())

    # Cross-business settlement_id on own business path -> 404
    assert (
        client.get(
            f"/businesses/{biz_a.id}/settlements/{sb['id']}", headers=sela_hdrs
        ).status_code
        == 404
    )

    # Seller detail strictly excludes admin/audit metadata
    r_sel_det = client.get(
        f"/businesses/{biz_a.id}/settlements/{s1['id']}", headers=sela_hdrs
    )
    assert r_sel_det.status_code == 200
    sel_det = r_sel_det.json()
    assert forbidden_keys.isdisjoint(sel_det.keys())
    assert forbidden_keys.isdisjoint(sel_det["settlement"].keys())
    assert "NEFT IFSC rejected" not in r_sel_det.text

    # Seller ledger & live balance (after 930 paid + 930 reversal - 30 adjustment -> 900 available)
    r_sel_ledger = client.get(
        f"/businesses/{biz_a.id}/ledger", headers=sela_hdrs
    )
    assert r_sel_ledger.status_code == 200
    ledger_body = r_sel_ledger.json()
    assert Decimal(ledger_body["balance"]["available_unsettled_balance"]) == Decimal(
        "900.00"
    )
    assert Decimal(ledger_body["balance"]["total_balance"]) == Decimal("900.00")
    for entry_row in ledger_body["items"]:
        assert "created_by_user_id" not in entry_row

    # Seller B sees only Seller B's 1 settlement
    r_selb = client.get(f"/businesses/{biz_b.id}/settlements", headers=selb_hdrs)
    assert r_selb.status_code == 200
    assert r_selb.json()["total"] == 1


def test_section7_post_creation_negative_balance_blocks_approve_and_pay_but_allows_fail_and_paid_replay(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    auth_headers,
):
    admin = create_marketplace_admin(email="adm_sec7@example.com")
    seller = create_user(email="sel_sec7@example.com")
    biz, _ = create_business_with_membership(
        user=seller, role="owner", name="Guard Seller"
    )
    _seed_ledger_earnings(db_session, business_id=biz.id, tag="sec7")  # +930.00
    hdrs = auth_headers(admin)

    # Create pending settlement claiming +930.00 -> available_unsettled_balance becomes 0.00
    r_create = client.post(
        "/admin/settlements",
        json={"business_id": str(biz.id), "idempotency_key": "sec7-s1"},
        headers=hdrs,
    )
    assert r_create.status_code == 201
    s1 = r_create.json()

    # Subsequent refund debit (-400.00) pushes available_unsettled_balance to -400.00
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-400.00"),
        currency="INR",
        source_type="refund",
        source_id=uuid.uuid4(),
        description="Post-batch full return debit",
    )
    db_session.commit()

    # Approving S1 must fail with 409 because unsettled balance is negative (-400.00)
    r_block_app = client.post(
        f"/admin/settlements/{s1['id']}/approve",
        json={"idempotency_key": "sec7-app-block"},
        headers=hdrs,
    )
    assert r_block_app.status_code == 409
    assert "negative available unsettled balance" in r_block_app.json()["detail"]

    # Rejected attempt persisted in outbox
    rej_rows = (
        db_session.execute(
            select(SettlementAuditOutbox).where(
                SettlementAuditOutbox.settlement_id == uuid.UUID(s1["id"]),
                SettlementAuditOutbox.outcome == "rejected",
            )
        )
        .scalars()
        .all()
    )
    assert len(rej_rows) >= 1

    # Fail S1 -> claims release -> negative refund carries forward -> net available becomes +530.00
    r_fail = client.post(
        f"/admin/settlements/{s1['id']}/fail",
        json={"reason": "Include refund debit before payout"},
        headers=hdrs,
    )
    assert r_fail.status_code == 200

    # Create S2 (includes refund debit -> net 530.00), approve S2 while balance == 0.00
    r_s2 = client.post(
        "/admin/settlements",
        json={"business_id": str(biz.id), "idempotency_key": "sec7-s2"},
        headers=hdrs,
    )
    assert r_s2.status_code == 201
    s2 = r_s2.json()
    assert Decimal(s2["net_payout_amount"]) == Decimal("530.00")
    assert (
        client.post(
            f"/admin/settlements/{s2['id']}/approve",
            json={"idempotency_key": "sec7-app-s2"},
            headers=hdrs,
        ).status_code
        == 200
    )

    # Another refund debit arrives AFTER approval (-200.00) -> pay MUST be blocked with 409!
    ref2_entry, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-200.00"),
        currency="INR",
        source_type="refund",
        source_id=uuid.uuid4(),
        description="Post-approval refund debit",
    )
    db_session.commit()

    r_block_pay = client.post(
        f"/admin/settlements/{s2['id']}/pay",
        json={
            "payout_method": "neft",
            "payout_reference": "UTR-SEC7-BLOCK",
            "idempotency_key": "sec7-pay-block",
        },
        headers=hdrs,
    )
    assert r_block_pay.status_code == 409
    assert "negative available unsettled balance" in r_block_pay.json()["detail"]

    # When offsetting credit restores available balance >= 0, S2 can be paid, and AFTER payout a new debit does NOT break idempotent pay replay!
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="seller_adjustment",
        amount=Decimal("200.00"),
        currency="INR",
        source_type="compensating_entry",
        source_id=ref2_entry.id,
        description="Offset refund debit",
    )
    db_session.commit()

    r_pay_ok = client.post(
        f"/admin/settlements/{s2['id']}/pay",
        json={
            "payout_method": "neft",
            "payout_reference": "UTR-SEC7-OK",
            "idempotency_key": "sec7-pay-ok",
        },
        headers=hdrs,
    )
    assert r_pay_ok.status_code == 200

    # Later negative debit arrives after S2 is already paid: replay of pay still succeeds idempotently!
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-150.00"),
        currency="INR",
        source_type="refund",
        source_id=uuid.uuid4(),
        description="Subsequent period refund",
    )
    db_session.commit()

    r_pay_replay = client.post(
        f"/admin/settlements/{s2['id']}/pay",
        json={
            "payout_method": "neft",
            "payout_reference": "UTR-SEC7-OK",
            "idempotency_key": "sec7-pay-ok",
        },
        headers=hdrs,
    )
    assert r_pay_replay.status_code == 200
    assert r_pay_replay.json()["status"] == "paid"


def test_settlement_audit_worker_delivery_dedup_sanitization_backoff_and_lease_recovery(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
):
    admin = create_marketplace_admin(email="adm_wrk_5c@example.com")
    seller = create_user(email="sel_wrk_5c@example.com")
    biz, _ = create_business_with_membership(user=seller, role="owner")
    _seed_ledger_earnings(db_session, business_id=biz.id, tag="wrk")

    s = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="wrk-s1",
        notes="Check Bearer secret_tok_999 token=abc1234",
    )
    approve_seller_settlement(db_session, settlement_id=s.id, actor_user=admin)
    fail_seller_settlement(
        db_session,
        settlement_id=s.id,
        actor_user=admin,
        reason="Temporary failure",
    )

    # Inject a poisoned metadata key + stale lease + pending order test
    outbox_rows = (
        db_session.execute(
            select(SettlementAuditOutbox).order_by(
                SettlementAuditOutbox.created_at.asc(),
                SettlementAuditOutbox.occurred_at.asc(),
                SettlementAuditOutbox.id.asc(),
            )
        )
        .scalars()
        .all()
    )
    assert len(outbox_rows) == 3

    # Verify sanitization helper scrubs secret tokens & bank details
    sanitized_dict = sanitize_audit_payload(
        {
            "settlement_number": s.settlement_number,
            "bank_account_number": "1234567890",
            "api_key": "rzp_live_secret",
            "notes": "Bearer header_secret_xyz",
        }
    )
    assert sanitized_dict["bank_account_number"] == "[REDACTED]"
    assert sanitized_dict["api_key"] == "[REDACTED]"
    assert "header_secret_xyz" not in sanitized_dict["notes"]
    assert "secret_tok_999" not in (sanitize_audit_text("Bearer secret_tok_999") or "")

    # 1. Simulate transient failure on first outbox event -> exponential backoff retry scheduled
    delivered_order: list[uuid.UUID] = []

    def _flaky_sink(ev: SettlementAuditOutbox, payload: dict):
        if ev.id == outbox_rows[0].id:
            raise RuntimeError("Transient webhook sink timeout token=secret_err_123")
        delivered_order.append(ev.id)

    summary1 = process_pending_settlement_audit_outbox(
        db_session,
        max_attempts=3,
        base_backoff_seconds=30,
        max_backoff_seconds=300,
        lease_renew_interval_seconds=None,
        delivery_sink=_flaky_sink,
    )
    assert summary1["retried"] == 1
    assert summary1["delivered"] == 2
    # Rows 2 and 3 delivered in chronological order
    assert delivered_order == [outbox_rows[1].id, outbox_rows[2].id]

    ev0 = db_session.get(SettlementAuditOutbox, outbox_rows[0].id)
    assert ev0.status == "pending"
    assert ev0.attempt_count == 1
    assert ev0.next_retry_at is not None
    assert "secret_err_123" not in (ev0.last_error or "")
    assert calculate_settlement_audit_retry_delay(1, base_backoff_seconds=30) == 30
    assert calculate_settlement_audit_retry_delay(2, base_backoff_seconds=30) == 60

    # Immediate rerun skips ev0 while next_retry_at is in the future
    summary2 = process_pending_settlement_audit_outbox(
        db_session,
        max_attempts=3,
        lease_renew_interval_seconds=None,
    )
    assert summary2["claimed"] == 0

    # Push next_retry_at into the past and verify max-attempt dead-letter behavior
    ev0.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    db_session.commit()

    def _always_fail(ev, payload):
        raise ConnectionError("Downstream down")

    process_pending_settlement_audit_outbox(
        db_session, max_attempts=3, lease_renew_interval_seconds=None, delivery_sink=_always_fail
    )
    db_session.refresh(ev0)
    assert ev0.status == "pending"
    assert ev0.attempt_count == 2
    ev0.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    db_session.commit()

    summary_dl = process_pending_settlement_audit_outbox(
        db_session, max_attempts=3, lease_renew_interval_seconds=None, delivery_sink=_always_fail
    )
    assert summary_dl["failed"] == 1
    db_session.refresh(ev0)
    assert ev0.status == "failed"
    assert ev0.attempt_count == 3
    assert ev0.next_retry_at is None

    # 2. Stale lease crash recovery + lease renewal + duplicate ReconciliationLog dedup
    ev_stale = SettlementAuditOutbox(
        id=uuid.uuid4(),
        idempotency_key=f"stale-test-{uuid.uuid4().hex}",
        settlement_id=s.id,
        business_id=biz.id,
        admin_user_id=admin.id,
        action_type="settlement_fail",
        previous_status="approved",
        resulting_status="failed",
        outcome="failed",
        notes="Lease crash test",
        sanitized_metadata={"settlement_number": s.settlement_number},
        status="processing",
        attempt_count=1,
        locked_until=datetime.now(timezone.utc) - timedelta(minutes=10),
        lease_token="dead-worker-lease",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(ev_stale)
    db_session.commit()

    # Wrong lease_token cannot renew lease
    assert (
        renew_settlement_audit_lease(
            db_session, ev_stale.id, lease_token="wrong-token"
        )
        is None
    )
    assert (
        renew_settlement_audit_lease(
            db_session, ev_stale.id, lease_token="dead-worker-lease"
        )
        is not None
    )
    # Expire lease again to test crash recovery
    ev_stale.locked_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    rec = recover_expired_settlement_audit_leases(db_session, max_attempts=5)
    assert rec["requeued"] == 1

    # Deliver recovered event, then reset delivered status to verify idempotent ReconciliationLog dedup
    sum_rec = process_pending_settlement_audit_outbox(
        db_session, max_attempts=5, lease_renew_interval_seconds=None
    )
    assert sum_rec["delivered"] == 1
    db_session.refresh(ev_stale)
    assert ev_stale.status == "delivered"

    ev_stale.status = "pending"
    ev_stale.delivered_at = None
    db_session.commit()
    sum_dup = process_pending_settlement_audit_outbox(
        db_session, max_attempts=5, lease_renew_interval_seconds=None
    )
    assert sum_dup["deduplicated"] == 1

    # ReconciliationLog count for stale event remained 1
    log_count = db_session.execute(
        select(func.count(ReconciliationLog.id)).where(
            ReconciliationLog.provider == "settlement_audit",
            ReconciliationLog.error_message.contains(ev_stale.idempotency_key),
        )
    ).scalar_one()
    assert log_count == 1

    # Strict financial read-only guarantee: settlement status, version, net payout & ledger untouched
    db_session.refresh(s)
    assert s.status == "failed"
    assert s.net_payout_amount == Decimal("930.00")
    assert (
        db_session.execute(select(func.count(SellerLedgerEntry.id))).scalar_one() == 4
    )


def test_monitoring_endpoints_track_settlement_audit_worker_and_do_not_pollute_reconciliation_failures(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    auth_headers,
):
    admin = create_marketplace_admin(email="adm_mon_5c@example.com")
    seller = create_user(email="sel_mon_5c@example.com")
    biz, _ = create_business_with_membership(user=seller, role="owner")
    _seed_ledger_earnings(db_session, business_id=biz.id, tag="mon")

    s = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="mon-s1",
    )
    fail_seller_settlement(
        db_session,
        settlement_id=s.id,
        actor_user=admin,
        reason="Manual hold",
    )

    process_pending_settlement_audit_outbox(
        db_session, lease_renew_interval_seconds=None, worker_id="sa-mon-1"
    )

    hdrs = auth_headers(admin)
    r_sa = client.get("/monitoring/settlement-audit", headers=hdrs)
    assert r_sa.status_code == 200
    sa_data = r_sa.json()
    assert sa_data["delivered_count"] == 2
    assert sa_data["pending_count"] == 0
    assert sa_data["dead_letter_failed_count"] == 0

    r_workers = client.get("/monitoring/workers", headers=hdrs)
    assert r_workers.status_code == 200
    assert "settlement_audit_worker" in r_workers.json()["workers"]
    assert (
        r_workers.json()["workers"]["settlement_audit_worker"]["current_status"]
        == "succeeded"
    )

    # Normal settlement_fail audit logs (result="audit_failed") must NOT appear as payment reconciliation failures
    r_fail = client.get("/monitoring/failures", headers=hdrs)
    assert r_fail.status_code == 200
    assert r_fail.json()["reconciliation_failures"] == []


def test_postgres_concurrent_audit_workers_skip_locked_deliver_disjoint_once(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        seeded = _seed_pg_users_and_sellers(setup)
        admin = seeded["admin"]
        biz_a = seeded["biz_a"]
        biz_b = seeded["biz_b"]
        outbox_ids: list[uuid.UUID] = []
        for idx in range(6):
            target_biz = biz_a if idx % 2 == 0 else biz_b
            ev = SettlementAuditOutbox(
                id=uuid.uuid4(),
                idempotency_key=f"pg-conc-{seeded['uid']}-{idx}",
                settlement_id=None,
                business_id=target_biz.id,
                admin_user_id=admin.id,
                action_type="seller_adjustment",
                previous_status=None,
                resulting_status=None,
                outcome="recorded",
                notes=f"Concurrent item {idx}",
                sanitized_metadata={"idx": idx},
                status="pending",
                attempt_count=0,
                occurred_at=datetime.now(timezone.utc) + timedelta(milliseconds=idx),
            )
            setup.add(ev)
            outbox_ids.append(ev.id)
        setup.commit()
    finally:
        setup.close()

    barrier = threading.Barrier(2)

    def _run_worker(worker_label: str):
        s = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            return process_pending_settlement_audit_outbox(
                s,
                batch_size=3,
                lease_renew_interval_seconds=None,
                worker_id=worker_label,
            )
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_worker, f"pg-sa-1-{seeded['uid']}")
        f2 = pool.submit(_run_worker, f"pg-sa-2-{seeded['uid']}")
        res1 = f1.result(timeout=15.0)
        res2 = f2.result(timeout=15.0)

    assert res1["claimed"] + res2["claimed"] == 6
    assert res1["delivered"] + res2["delivered"] == 6
    assert res1["deduplicated"] == 0 and res2["deduplicated"] == 0

    verify = SessionLocal()
    try:
        rows = (
            verify.execute(
                select(SettlementAuditOutbox).where(
                    SettlementAuditOutbox.id.in_(outbox_ids)
                )
            )
            .scalars()
            .all()
        )
        assert all(r.status == "delivered" and r.attempt_count == 1 for r in rows)
        log_count = verify.execute(
            select(func.count(ReconciliationLog.id)).where(
                ReconciliationLog.provider == "settlement_audit",
                ReconciliationLog.error_message.contains(f"pg-conc-{seeded['uid']}"),
            )
        ).scalar_one()
        assert log_count == 6
    finally:
        verify.close()


def test_postgres_concurrent_negative_adjustment_vs_settlement_pay_race(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        seeded = _seed_pg_users_and_sellers(setup)
        admin = seeded["admin"]
        biz = seeded["biz_a"]
        _seed_ledger_earnings(setup, business_id=biz.id, tag="race5c")  # +930.00
        s = create_seller_settlement(
            setup,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key=f"race-create-{seeded['uid']}",
        )
        approve_seller_settlement(setup, settlement_id=s.id, actor_user=admin)
        sid = s.id
        adm_id = admin.id
        biz_id = biz.id
    finally:
        setup.close()

    barrier = threading.Barrier(2)

    def _pay_task():
        db = SessionLocal()
        try:
            adm = db.get(User, adm_id)
            barrier.wait(timeout=5.0)
            res = mark_seller_settlement_paid(
                db,
                settlement_id=sid,
                actor_user=adm,
                payout_method="neft",
                payout_reference=f"UTR-RACE-{seeded['uid']}",
            )
            return ("paid", res.status)
        except SettlementStateError as exc:
            return ("blocked", str(exc))
        finally:
            db.close()

    def _adj_task():
        db = SessionLocal()
        try:
            adm = db.get(User, adm_id)
            barrier.wait(timeout=5.0)
            entry = record_settlement_correction_adjustment(
                db,
                business_id=biz_id,
                amount=Decimal("-500.00"),
                currency="INR",
                description="Concurrent chargeback debit",
                actor_user=adm,
                idempotency_key=f"race-adj-{seeded['uid']}",
            )
            return ("adjusted", str(entry.amount))
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fp = pool.submit(_pay_task)
        fa = pool.submit(_adj_task)
        pay_res = fp.result(timeout=15.0)
        adj_res = fa.result(timeout=15.0)

    assert adj_res[0] == "adjusted"
    verify = SessionLocal()
    try:
        bal = get_seller_balance(verify, business_id=biz_id, currency="INR")
        settled = verify.get(SellerSettlement, sid)
        # Canonical Business FOR UPDATE serializes pay vs adjustment cleanly:
        # Either adjustment committed first -> pay blocked with 409/SettlementStateError & net total = +430.00
        # Or pay committed first -> settlement paid (+930 paid out) and carry-forward debit remains unsettled (-500.00 available, -500.00 total)
        if pay_res[0] == "blocked":
            assert settled.status == "approved"
            assert bal["total_balance"] == Decimal("430.00")
            assert bal["available_unsettled_balance"] == Decimal("-500.00")
        else:
            assert settled.status == "paid"
            assert bal["total_balance"] == Decimal("-500.00")
            assert bal["available_unsettled_balance"] == Decimal("-500.00")
            assert bal["settled_payout_total"] == Decimal("-930.00")
    finally:
        verify.close()


def test_alembic_o2d3e4f5a6b7_upgrade_downgrade_and_safety_guard_isolated_postgres():
    """Verify migration o2d3e4f5a6b7 upgrade, safety downgrade refusal on active leases, and clean downgrade/re-upgrade on an ephemeral DB."""
    backend_dir = Path(__file__).resolve().parents[1]
    with ephemeral_pg_session_factory() as (pg_engine, SessionLocal):
        ephemeral_url_str = pg_engine.url.render_as_string(hide_password=False)
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
        alembic_cfg.set_main_option("prepend_sys_path", str(backend_dir))

        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = ephemeral_url_str

            # Seed one active processing lease -> downgrade must refuse loudly instead of dropping columns
            db = SessionLocal()
            try:
                uid = uuid.uuid4().hex[:8]
                biz = Business(
                    name=f"MigBiz {uid}",
                    slug=f"migbiz-{uid}",
                    business_type="retail",
                    currency="INR",
                    status="active",
                    approval_status="approved",
                )
                db.add(biz)
                db.flush()
                ev = SettlementAuditOutbox(
                    id=uuid.uuid4(),
                    idempotency_key=f"mig-lease-{uid}",
                    business_id=biz.id,
                    action_type="settlement_create",
                    outcome="created",
                    status="processing",
                    locked_until=datetime.now(timezone.utc) + timedelta(minutes=5),
                    lease_token="active-lease",
                    occurred_at=datetime.now(timezone.utc),
                )
                db.add(ev)
                db.commit()
            finally:
                db.close()

            with pytest.raises(RuntimeError, match="active leases"):
                command.downgrade(alembic_cfg, "n1c2d3e4f5a6")

            # Complete delivery cleanly -> downgrade to n1c2d3e4f5a6 now succeeds, then re-upgrade to head
            db = SessionLocal()
            try:
                db.execute(
                    text(
                        """
                        UPDATE settlement_audit_outbox
                        SET status = 'delivered',
                            delivered_at = NOW(),
                            locked_until = NULL,
                            lease_token = NULL,
                            next_retry_at = NULL
                        """
                    )
                )
                db.commit()
            finally:
                db.close()

            command.downgrade(alembic_cfg, "n1c2d3e4f5a6")
            with pg_engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                assert rev == "n1c2d3e4f5a6"
                cols = {
                    r[0]
                    for r in conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns WHERE table_name = 'settlement_audit_outbox'"
                        )
                    ).all()
                }
                assert "lease_token" not in cols
                assert "status" not in cols

            command.upgrade(alembic_cfg, "o2d3e4f5a6b7")
            with pg_engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                assert rev == "o2d3e4f5a6b7"
                delivered_status = conn.execute(
                    text("SELECT status FROM settlement_audit_outbox")
                ).scalar_one()
                assert delivered_status == "delivered"
        finally:
            settings.DATABASE_URL = orig_url


def test_settlement_api_pagination_filtering_and_validation_edges(
    client: TestClient,
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
    create_store,
    auth_headers,
):
    admin = create_marketplace_admin(email="adm_edge_5c@example.com")
    seller = create_user(email="sel_edge_5c@example.com")
    other_seller = create_user(email="oth_edge_5c@example.com")
    biz, _ = create_business_with_membership(user=seller, role="owner", name="Edge Biz")
    other_biz, _ = create_business_with_membership(
        user=other_seller, role="owner", name="Other Edge Biz"
    )
    other_store = create_store(business=other_biz, name="Other Store")
    cart = Cart(
        session_id=uuid.uuid4(),
        currency="INR",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db_session.add(cart)
    db_session.flush()
    order_other = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8]}",
        cart_id=cart.id,
        customer_name="Guest",
        customer_email="guest@example.com",
        customer_phone="9999999999",
        shipping_address={"line1": "123 St", "city": "BLR"},
        status="pending",
        payment_status="unpaid",
        refund_status="none",
        currency="INR",
        subtotal=Decimal("100.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("100.00"),
    )
    db_session.add(order_other)
    db_session.flush()
    so_other = SellerOrder(
        marketplace_order_id=order_other.id,
        business_id=other_biz.id,
        store_id=other_store.id,
        seller_order_number=f"SO-{uuid.uuid4().hex[:8]}",
        status="pending",
        refund_status="none",
        currency="INR",
        subtotal=Decimal("100.00"),
        shipping_fee=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_amount=Decimal("100.00"),
        commission_rate=Decimal("0.1000"),
        commission_amount=Decimal("10.00"),
        gateway_fee_amount=Decimal("0.00"),
        net_seller_amount=Decimal("90.00"),
    )
    db_session.add(so_other)
    db_session.commit()

    adm_hdrs = auth_headers(admin)
    sel_hdrs = auth_headers(seller)

    # Seed gross +200.00 and refund debit -300.00 => net -100.00 (cannot settle, non-positive)
    e_pos, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("200.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
        description="Sale 1",
    )
    e_neg, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-300.00"),
        currency="INR",
        source_type="refund",
        source_id=uuid.uuid4(),
        description="Large refund",
    )
    db_session.commit()

    r_neg_create = client.post(
        "/admin/settlements",
        json={"business_id": str(biz.id), "idempotency_key": "edge-neg"},
        headers=adm_hdrs,
    )
    assert r_neg_create.status_code == 422

    # Cherry-picking only positive entry while omitting negative debit -> 422
    r_omit_neg = client.post(
        "/admin/settlements",
        json={
            "business_id": str(biz.id),
            "idempotency_key": "edge-omit",
            "ledger_entry_ids": [str(e_pos.id)],
        },
        headers=adm_hdrs,
    )
    assert r_omit_neg.status_code == 422

    # Cross-business seller_order_id rejected with 422 on adjustment endpoint
    r_cross_so = client.post(
        f"/admin/settlements/businesses/{biz.id}/adjustments",
        json={
            "amount": "150.00",
            "currency": "INR",
            "description": "Offset credit",
            "seller_order_id": str(so_other.id),
            "confirm_adjustment": True,
        },
        headers=adm_hdrs,
    )
    assert r_cross_so.status_code == 422

    # Post valid offset adjustment (+150.00) and check seller ledger pagination & filters
    r_adj_ok = client.post(
        f"/admin/settlements/businesses/{biz.id}/adjustments",
        json={
            "amount": "150.00",
            "currency": "INR",
            "description": "Valid offset credit",
            "confirm_adjustment": True,
            "idempotency_key": "edge-offset-1",
        },
        headers=adm_hdrs,
    )
    assert r_adj_ok.status_code == 201

    r_page = client.get(
        f"/businesses/{biz.id}/ledger",
        params={"page": 1, "page_size": 2},
        headers=sel_hdrs,
    )
    assert r_page.status_code == 200
    assert r_page.json()["total"] == 3
    assert len(r_page.json()["items"]) == 2
    assert r_page.json()["total_pages"] == 2
    assert Decimal(r_page.json()["balance"]["available_unsettled_balance"]) == Decimal(
        "50.00"
    )

    r_filt = client.get(
        f"/businesses/{biz.id}/ledger",
        params={"entry_type": "seller_adjustment"},
        headers=sel_hdrs,
    )
    assert r_filt.status_code == 200
    assert r_filt.json()["total"] == 1
    assert r_filt.json()["items"][0]["entry_type"] == "seller_adjustment"

    assert (
        client.get(
            f"/businesses/{biz.id}/ledger",
            params={"entry_type": "invalid_type"},
            headers=sel_hdrs,
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/businesses/{biz.id}/settlements",
            params={"status": "invalid_status"},
            headers=sel_hdrs,
        ).status_code
        == 400
    )
    # Valid missing settlement UUID returns 404 on admin & seller detail endpoints
    missing_id = str(uuid.uuid4())
    assert client.get(f"/admin/settlements/{missing_id}", headers=adm_hdrs).status_code == 404
    assert (
        client.get(f"/businesses/{biz.id}/settlements/{missing_id}", headers=sel_hdrs).status_code
        == 404
    )
    # Ensure negative entry remains in scope / referenced cleanly
    assert e_neg.business_id == biz.id


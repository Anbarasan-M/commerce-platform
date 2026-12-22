from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import re
import threading
import uuid

import pytest
from sqlalchemy import event, func, select, text

from app.models.admin_audit_outbox import AdminAuditOutbox
from app.models.business import Business
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_settlement import SellerSettlement, SellerSettlementItem
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.user import User
from app.models.user_role import UserRole
from app.services.ledger_service import (
    get_seller_balance,
    post_compensating_entry,
    post_ledger_entry,
    post_seller_adjustment,
)
from app.services.settlement_service import (
    DuplicatePayoutReferenceError,
    LedgerEntryAlreadyClaimedError,
    SettlementIdempotencyConflictError,
    SettlementNotFoundError,
    SettlementStateError,
    SettlementValidationError,
    approve_seller_settlement,
    create_seller_settlement,
    fail_seller_settlement,
    mark_seller_settlement_paid,
    preview_seller_settlement,
    record_settlement_correction_adjustment,
    reverse_paid_settlement_via_adjustment,
)


def _seed_pg_biz_and_admins(db, *, currency: str = "INR") -> dict:
    uid = uuid.uuid4().hex[:8]
    admin1 = User(
        first_name="Adm1",
        last_name="Sett5B",
        email=f"adm1-5b-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    admin2 = User(
        first_name="Adm2",
        last_name="Sett5B",
        email=f"adm2-5b-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    inactive_adm = User(
        first_name="Inact",
        last_name="Sett5B",
        email=f"inact-5b-{uid}@example.com",
        password_hash="h",
        is_active=False,
    )
    seller = User(
        first_name="Seller",
        last_name="Sett5B",
        email=f"sel-5b-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    db.add_all([admin1, admin2, inactive_adm, seller])
    db.flush()
    db.add_all(
        [
            UserRole(user_id=admin1.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=admin2.id, role="MARKETPLACE_ADMIN"),
            UserRole(user_id=inactive_adm.id, role="MARKETPLACE_ADMIN"),
        ]
    )
    biz = Business(
        name=f"Sett5B Biz {uid}",
        slug=f"sett5b-{uid}",
        business_type="retail",
        currency=currency,
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.commit()
    for obj in (admin1, admin2, inactive_adm, seller, biz):
        db.refresh(obj)
    return {
        "uid": uid,
        "admin1": admin1,
        "admin2": admin2,
        "inactive_admin": inactive_adm,
        "seller": seller,
        "business": biz,
    }


def _seed_earning_bundle(
    db,
    *,
    business_id: uuid.UUID,
    currency: str = "INR",
    gross: Decimal = Decimal("1000.00"),
    shipping: Decimal = Decimal("50.00"),
    commission: Decimal = Decimal("-100.00"),
    gw_fee: Decimal = Decimal("-20.00"),
) -> dict[str, SellerLedgerEntry]:
    src = uuid.uuid4()
    result: dict[str, SellerLedgerEntry] = {}
    if gross != Decimal("0.00"):
        result["gross"], _ = post_ledger_entry(
            db,
            business_id=business_id,
            entry_type="gross_earning",
            amount=gross,
            currency=currency,
            source_type="seller_order",
            source_id=src,
        )
    if shipping != Decimal("0.00"):
        result["shipping"], _ = post_ledger_entry(
            db,
            business_id=business_id,
            entry_type="shipping_earning",
            amount=shipping,
            currency=currency,
            source_type="seller_order",
            source_id=src,
        )
    if commission != Decimal("0.00"):
        result["commission"], _ = post_ledger_entry(
            db,
            business_id=business_id,
            entry_type="marketplace_commission",
            amount=commission,
            currency=currency,
            source_type="seller_order",
            source_id=src,
        )
    if gw_fee != Decimal("0.00"):
        result["gateway_fee"], _ = post_ledger_entry(
            db,
            business_id=business_id,
            entry_type="gateway_fee",
            amount=gw_fee,
            currency=currency,
            source_type="seller_order",
            source_id=src,
        )
    db.commit()
    return result


# =====================================================================
# 1. PREVIEW, VALIDATION, CHERRY-PICK PREVENTION & LIFECYCLE
# =====================================================================


def test_settlement_preview_calculations_ineligible_reasons_and_no_mutation(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
):
    admin = create_marketplace_admin(email="prev_admin@example.com")
    seller = create_user(email="prev_seller@example.com")
    biz, _ = create_business_with_membership(user=seller, role="owner", name="Preview Biz")
    biz_usd, _ = create_business_with_membership(user=seller, role="owner", name="Preview USD")
    biz_usd.currency = "USD"
    db_session.commit()

    # Empty eligible balance preview returns can_settle=False without mutating DB
    empty_prev = preview_seller_settlement(db_session, business_id=biz.id, actor_user=admin)
    assert empty_prev["can_settle"] is False
    assert empty_prev["proposed_settlement_amount"] is None
    assert empty_prev["available_unsettled_balance"] == Decimal("0.00")
    assert empty_prev["eligible_ledger_entries"] == []
    assert empty_prev["ineligible_ledger_entries"] == []
    assert db_session.execute(select(func.count(SellerSettlement.id))).scalar_one() == 0

    # Batch 1: settled/paid (net 450.00 -> generates settlement_payout -450.00)
    b1 = _seed_earning_bundle(
        db_session,
        business_id=biz.id,
        gross=Decimal("500.00"),
        shipping=Decimal("10.00"),
        commission=Decimal("-50.00"),
        gw_fee=Decimal("-10.00"),
    )
    s_paid = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="prev-b1",
    )
    s_paid = approve_seller_settlement(db_session, settlement_id=s_paid.id, actor_user=admin)
    s_paid = mark_seller_settlement_paid(
        db_session,
        settlement_id=s_paid.id,
        actor_user=admin,
        payout_method="neft",
        payout_reference="utr-prev-paid-1",
    )

    # Batch 2: failed -> entries MUST reappear in preview as eligible
    b2 = _seed_earning_bundle(
        db_session,
        business_id=biz.id,
        gross=Decimal("300.00"),
        shipping=Decimal("20.00"),
        commission=Decimal("-30.00"),
        gw_fee=Decimal("-5.00"),
    )
    s_fail = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="prev-b2-fail",
    )
    fail_seller_settlement(
        db_session, settlement_id=s_fail.id, actor_user=admin, reason="Wrong bank account"
    )

    # Batch 3: pending (200.00) & Batch 4: approved (150.00)
    e_pend, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("200.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()
    s_pend = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="prev-b3-pend",
        ledger_entry_ids=[e_pend.id, b2["gross"].id, b2["shipping"].id, b2["commission"].id, b2["gateway_fee"].id],
    )
    # Wait: leave b2 free cleanly in a separate test; check pending & approved isolation explicitly:
    fail_seller_settlement(db_session, settlement_id=s_pend.id, actor_user=admin, reason="Split test")

    s_pend_only = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="prev-b3-pend-only",
        ledger_entry_ids=[e_pend.id, b2["commission"].id, b2["gateway_fee"].id],  # net = 165.00
    )

    e_appr, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("150.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()
    s_appr_only = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="prev-b4-appr-only",
        ledger_entry_ids=[e_appr.id],
    )
    approve_seller_settlement(db_session, settlement_id=s_appr_only.id, actor_user=admin)

    # New eligible refund debit + commission reversal + adjustment on remaining b2 positive entries (320)
    rf_id = uuid.uuid4()
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-100.00"),
        currency="INR",
        source_type="refund",
        source_id=rf_id,
    )
    post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="commission_reversal",
        amount=Decimal("10.00"),
        currency="INR",
        source_type="refund",
        source_id=rf_id,
    )
    post_seller_adjustment(
        db_session,
        business_id=biz.id,
        amount=Decimal("-30.00"),
        currency="INR",
        description="Damaged packaging fee",
        actor_user=admin,
    )
    # Seed raw cross-currency entry on biz_usd to verify preview isolation
    post_ledger_entry(
        db_session,
        business_id=biz_usd.id,
        entry_type="gross_earning",
        amount=Decimal("75.00"),
        currency="USD",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()

    # Remaining eligible for INR: b2["gross"](300) + b2["shipping"](20) - 100 + 10 - 30 = 200.00
    pre_count_s = db_session.execute(select(func.count(SellerSettlement.id))).scalar_one()
    pre_count_l = db_session.execute(select(func.count(SellerLedgerEntry.id))).scalar_one()

    prev = preview_seller_settlement(db_session, business_id=biz.id, actor_user=admin)
    assert prev["currency"] == "INR"
    assert prev["can_settle"] is True
    assert prev["proposed_settlement_amount"] == Decimal("200.00")
    assert prev["available_unsettled_balance"] == Decimal("200.00")
    assert prev["existing_pending_settlement_balance"] == Decimal("165.00")
    assert prev["existing_approved_settlement_balance"] == Decimal("150.00")
    assert prev["pending_settlement_balance"] == Decimal("315.00")
    assert prev["previously_paid_payout_total"] == Decimal("-450.00")
    # total_balance = available(200) + pending(315) + paid_net(450) - paid_payout(450) = 515.00
    assert prev["total_ledger_balance"] == Decimal("515.00")

    assert prev["summary"]["gross_amount"] == Decimal("320.00")
    assert prev["summary"]["commission_amount"] == Decimal("10.00")
    assert prev["summary"]["refund_amount"] == Decimal("-100.00")
    assert prev["summary"]["adjustment_amount"] == Decimal("-30.00")
    assert prev["summary"]["net_payout_amount"] == Decimal("200.00")

    reasons_seen = {row["reason"] for row in prev["ineligible_ledger_entries"]}
    assert {
        "settlement_payout_entry",
        "already_settled_in_paid_batch",
        "claimed_by_pending_settlement",
        "claimed_by_approved_settlement",
    }.issubset(reasons_seen)

    # Confirm preview caused zero DB mutations
    assert db_session.execute(select(func.count(SellerSettlement.id))).scalar_one() == pre_count_s
    assert db_session.execute(select(func.count(SellerLedgerEntry.id))).scalar_one() == pre_count_l

    # USD seller preview completely isolated
    prev_usd = preview_seller_settlement(
        db_session, business_id=biz_usd.id, currency="usd", actor_user=admin
    )
    assert prev_usd["currency"] == "USD"
    assert prev_usd["proposed_settlement_amount"] == Decimal("75.00")
    with pytest.raises(SettlementValidationError, match="Currency mismatch"):
        preview_seller_settlement(
            db_session, business_id=biz.id, currency="USD", actor_user=admin
        )


def test_settlement_cherry_picking_negative_carry_forward_and_idempotency_conflicts(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
):
    admin = create_marketplace_admin(email="rule_admin@example.com")
    seller = create_user(email="rule_seller@example.com")
    biz, _ = create_business_with_membership(user=seller, role="owner", name="Rule Biz")

    e_pos1, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("400.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    e_pos2, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("300.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    e_neg, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="refund_debit",
        amount=Decimal("-800.00"),
        currency="INR",
        source_type="refund",
        source_id=uuid.uuid4(),
    )
    db_session.commit()

    # Net is -100.00 (negative balance carries forward)
    neg_prev = preview_seller_settlement(db_session, business_id=biz.id, actor_user=admin)
    assert neg_prev["can_settle"] is False
    assert neg_prev["proposed_settlement_amount"] is None
    assert neg_prev["available_unsettled_balance"] == Decimal("-100.00")

    with pytest.raises(SettlementValidationError, match="non-positive"):
        create_seller_settlement(
            db_session, business_id=biz.id, actor_user=admin, idempotency_key="neg-sweep"
        )

    # Attempting to cherry-pick positive entries while ignoring negative debit rejected
    with pytest.raises(SettlementValidationError, match="Cannot omit eligible negative"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="cherry-pick",
            ledger_entry_ids=[e_pos1.id, e_pos2.id],
        )

    # Duplicate IDs & empty IDs & blank idempotency key rejected
    with pytest.raises(SettlementValidationError, match="Duplicate ledger_entry_id"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="dup-ids",
            ledger_entry_ids=[e_pos1.id, e_pos1.id],
        )
    with pytest.raises(SettlementValidationError, match="idempotency_key"):
        create_seller_settlement(
            db_session, business_id=biz.id, actor_user=admin, idempotency_key="   "
        )

    # Subsequent credit (+500) brings net to +400 -> selective + full sweep allowed
    e_pos3, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("500.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()

    # Selective settlement omitting positive e_pos2 IS allowed as long as ALL debits (e_neg) are included
    s_sel = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="idem-sel-1",
        ledger_entry_ids=[e_pos1.id, e_pos3.id, e_neg.id],  # 400 + 500 - 800 = +100.00
        notes="Selective batch 1",
    )
    assert s_sel.net_payout_amount == Decimal("100.00")
    # Remaining e_pos2 (+300.00) stays eligible in next sweep!

    # Create valid sweep settling remaining +300.00 (e_pos2)
    s1 = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="idem-valid-1",
        notes="Weekly batch 1",
    )
    assert s1.net_payout_amount == Decimal("300.00")

    # Missing business / settlement / float adjustment assertions
    with pytest.raises(SettlementNotFoundError):
        preview_seller_settlement(db_session, business_id=uuid.uuid4(), actor_user=admin)
    with pytest.raises(SettlementNotFoundError):
        approve_seller_settlement(db_session, settlement_id=uuid.uuid4(), actor_user=admin)
    with pytest.raises(TypeError, match="Decimal"):
        record_settlement_correction_adjustment(
            db_session,
            business_id=biz.id,
            amount=10.0,  # type: ignore[arg-type]
            currency="INR",
            description="Float rejected",
            actor_user=admin,
        )

    # Even if new earning arrives later, replaying exact sweep request returns existing s1 idempotently!
    e_later, _ = post_ledger_entry(
        db_session,
        business_id=biz.id,
        entry_type="gross_earning",
        amount=Decimal("50.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()

    s1_replay = create_seller_settlement(
        db_session,
        business_id=biz.id,
        actor_user=admin,
        idempotency_key="idem-valid-1",
        notes="Weekly batch 1",
    )
    assert s1_replay.id == s1.id

    # Conflicting parameters with same idempotency_key rejected
    with pytest.raises(SettlementIdempotencyConflictError, match="different notes"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="idem-valid-1",
            notes="Different notes",
        )
    with pytest.raises(SettlementIdempotencyConflictError, match="different ledger entries"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="idem-valid-1",
            notes="Weekly batch 1",
            ledger_entry_ids=[e_later.id],
        )
    with pytest.raises(SettlementValidationError, match="Currency mismatch"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="idem-valid-1",
            currency="USD",
        )

    # Duplicate active ledger claim rejected explicitly
    with pytest.raises(LedgerEntryAlreadyClaimedError, match="already claimed"):
        create_seller_settlement(
            db_session,
            business_id=biz.id,
            actor_user=admin,
            idempotency_key="idem-dup-claim",
            ledger_entry_ids=[e_pos1.id],
        )


def test_settlement_authorization_full_lifecycle_reversal_and_outbox_postgres(
    pg_isolated_session_factory,
):
    pg_engine, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin_outbox_before = db.execute(
            select(func.count(AdminAuditOutbox.id))
        ).scalar_one()
        seeded = _seed_pg_biz_and_admins(db, currency="INR")
        admin1 = seeded["admin1"]
        admin2 = seeded["admin2"]
        inactive_admin = seeded["inactive_admin"]
        seller = seeded["seller"]
        biz = seeded["business"]

        bundle = _seed_earning_bundle(db, business_id=biz.id)  # +1000 +50 -100 -20 = +930.00
        db.commit()

        # Non-admin & inactive admin blocked across all operations
        for bad_actor in (seller, inactive_admin):
            with pytest.raises(PermissionError, match="active MARKETPLACE_ADMIN"):
                preview_seller_settlement(db, business_id=biz.id, actor_user=bad_actor)
            with pytest.raises(PermissionError, match="active MARKETPLACE_ADMIN"):
                create_seller_settlement(
                    db, business_id=biz.id, actor_user=bad_actor, idempotency_key="auth-create"
                )

        # Create pending settlement with sensitive-looking note token that must be scrubbed in outbox
        s_fail = create_seller_settlement(
            db,
            business_id=biz.id,
            actor_user=admin1,
            idempotency_key=f"auth-fail-{seeded['uid']}",
            notes="Approve check token=my_super_secret_token",
        )
        assert s_fail.status == "pending"
        assert s_fail.version == 1

        # Cannot mark pending settlement paid directly
        with pytest.raises(SettlementStateError, match="must be approved"):
            mark_seller_settlement_paid(
                db,
                settlement_id=s_fail.id,
                actor_user=admin1,
                payout_method="neft",
                payout_reference="UTR-SHOULD-FAIL-1",
            )

        # Non-admin / inactive admin cannot approve, fail, pay, reverse, or adjust
        for bad_actor in (seller, inactive_admin):
            with pytest.raises(PermissionError):
                approve_seller_settlement(db, settlement_id=s_fail.id, actor_user=bad_actor)
            with pytest.raises(PermissionError):
                fail_seller_settlement(
                    db, settlement_id=s_fail.id, actor_user=bad_actor, reason="blocked"
                )

        # Approve (pending -> approved), idempotent replay preserves metadata
        s_fail = approve_seller_settlement(
            db, settlement_id=s_fail.id, actor_user=admin1, expected_version=1
        )
        assert s_fail.status == "approved"
        assert s_fail.version == 2
        orig_approved_at = s_fail.approved_at
        s_fail_replay = approve_seller_settlement(db, settlement_id=s_fail.id, actor_user=admin2)
        assert s_fail_replay.approved_at == orig_approved_at
        assert s_fail_replay.approved_by_user_id == admin1.id
        assert s_fail_replay.version == 2

        # Fail approved settlement (approved -> failed) releases items atomically inside PG trigger tx
        s_failed = fail_seller_settlement(
            db,
            settlement_id=s_fail.id,
            actor_user=admin2,
            reason="Beneficiary IFSC verification failed",
            expected_version=2,
        )
        assert s_failed.status == "failed"
        assert s_failed.failed_by_user_id == admin2.id
        assert s_failed.version == 3

        # Re-approve or mark paid on failed settlement forbidden
        with pytest.raises(SettlementStateError, match="failed"):
            approve_seller_settlement(db, settlement_id=s_failed.id, actor_user=admin1)
        with pytest.raises(SettlementStateError, match="failed"):
            mark_seller_settlement_paid(
                db,
                settlement_id=s_failed.id,
                actor_user=admin1,
                payout_method="neft",
                payout_reference="UTR-NOPE",
            )

        # After failure, all 4 entries are eligible again for retry settlement -> approve -> pay!
        s_retry = create_seller_settlement(
            db,
            business_id=biz.id,
            actor_user=admin1,
            idempotency_key=f"retry-paid-{seeded['uid']}",
        )
        s_retry = approve_seller_settlement(db, settlement_id=s_retry.id, actor_user=admin1)
        with pytest.raises(SettlementValidationError, match="blank"):
            mark_seller_settlement_paid(
                db,
                settlement_id=s_retry.id,
                actor_user=admin1,
                payout_method="imps",
                payout_reference="   ",
            )

        utr = f"UTR-OK-{seeded['uid']}".upper()
        s_paid = mark_seller_settlement_paid(
            db,
            settlement_id=s_retry.id,
            actor_user=admin2,
            payout_method=" IMPS ",
            payout_reference=f" {utr.lower()} ",
        )
        assert s_paid.status == "paid"
        assert s_paid.payout_method == "imps"
        assert s_paid.payout_reference == utr

        # Replay mark_paid with same normalized method/UTR is idempotent (exactly 1 payout ledger entry)
        s_paid_replay = mark_seller_settlement_paid(
            db,
            settlement_id=s_paid.id,
            actor_user=admin1,
            payout_method="imps",
            payout_reference=utr,
        )
        assert s_paid_replay.id == s_paid.id
        payout_rows = (
            db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.source_type == "settlement",
                    SellerLedgerEntry.source_id == s_paid.id,
                    SellerLedgerEntry.entry_type == "settlement_payout",
                )
            )
            .scalars()
            .all()
        )
        assert len(payout_rows) == 1
        assert payout_rows[0].amount == Decimal("-930.00")

        # Conflicting UTR on already-paid settlement OR fail on paid settlement rejected
        with pytest.raises(SettlementStateError, match="different payout details"):
            mark_seller_settlement_paid(
                db,
                settlement_id=s_paid.id,
                actor_user=admin1,
                payout_method="imps",
                payout_reference="UTR-DIFFERENT-99",
            )
        with pytest.raises(SettlementStateError, match="paid settlement"):
            fail_seller_settlement(
                db, settlement_id=s_paid.id, actor_user=admin1, reason="Cannot fail paid"
            )

        # Duplicate global UTR across another business/settlement rejected without altering s_other
        seeded_b2 = _seed_pg_biz_and_admins(db, currency="INR")
        _seed_earning_bundle(
            db,
            business_id=seeded_b2["business"].id,
            gross=Decimal("100.00"),
            shipping=Decimal("0.00"),
            commission=Decimal("-10.00"),
            gw_fee=Decimal("0.00"),
        )
        s_b2 = create_seller_settlement(
            db,
            business_id=seeded_b2["business"].id,
            actor_user=admin1,
            idempotency_key=f"b2-{seeded['uid']}",
        )
        s_b2 = approve_seller_settlement(db, settlement_id=s_b2.id, actor_user=admin1)
        with pytest.raises(DuplicatePayoutReferenceError, match="already recorded"):
            mark_seller_settlement_paid(
                db,
                settlement_id=s_b2.id,
                actor_user=admin1,
                payout_method="rtgs",
                payout_reference=f"  {utr.lower()}  ",
            )
        db.expire_all()
        s_b2_refreshed = db.get(SellerSettlement, s_b2.id)
        assert s_b2_refreshed.status == "approved"
        assert s_b2_refreshed.payout_reference is None

        # Mistakenly paid settlement recovery via compensating adjustment (no paid row mutation!)
        comp = reverse_paid_settlement_via_adjustment(
            db,
            settlement_id=s_paid.id,
            reason="Bank returned wire after mistaken mark_paid",
            actor_user=admin1,
        )
        assert comp.amount == Decimal("930.00")
        assert comp.source_type == "settlement_reversal"
        # Replaying reverse is completely idempotent (1 reversal entry)
        comp_replay = reverse_paid_settlement_via_adjustment(
            db,
            settlement_id=s_paid.id,
            reason="Bank returned wire after mistaken mark_paid",
            actor_user=admin1,
        )
        assert comp_replay.id == comp.id

        # Record additional corrective overpayment debit linked cleanly to s_b2
        adj_err = record_settlement_correction_adjustment(
            db,
            business_id=biz.id,
            amount=Decimal("-30.00"),
            currency="INR",
            description="Fee reconciliation adjustment",
            actor_user=admin2,
            settlement_id=s_paid.id,
        )
        assert adj_err.amount == Decimal("-30.00")

        # Net available balance is now +930 - 30 = 900.00 while original paid settlement stays immutable!
        bal = get_seller_balance(db, business_id=biz.id)
        assert bal["available_unsettled_balance"] == Decimal("900.00")
        assert bal["settled_payout_total"] == Decimal("-930.00")

        # SettlementAuditOutbox captured create, approve, fail, pay, reverse, adjustment, and rejections,
        # sanitized secrets, and left AdminAuditOutbox completely untouched!
        outbox_rows = (
            db.execute(
                select(SettlementAuditOutbox).where(
                    SettlementAuditOutbox.business_id == biz.id
                )
            )
            .scalars()
            .all()
        )
        actions_recorded = {(row.action_type, row.outcome) for row in outbox_rows}
        assert {
            ("settlement_create", "created"),
            ("settlement_approve", "approved"),
            ("settlement_fail", "failed"),
            ("settlement_pay", "paid"),
            ("settlement_reverse", "compensated"),
            ("seller_adjustment", "recorded"),
            ("settlement_pay", "rejected"),
            ("settlement_fail", "rejected"),
        }.issubset(actions_recorded)
        assert all(
            row.notes is None or "my_super_secret_token" not in row.notes
            for row in outbox_rows
        )
        assert (
            db.execute(select(func.count(AdminAuditOutbox.id))).scalar_one()
            == admin_outbox_before
        )
    finally:
        db.rollback()
        db.close()


def test_historical_legacy_settlement_compatibility_postgres(pg_isolated_session_factory):
    """
    Verify pre-5A grandfathered settlements (is_legacy=True with missing approved_at / payout_reference)
    work safely with Phase 5B services and triggers without mutating historical metadata.
    """
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin_outbox_before = db.execute(
            select(func.count(AdminAuditOutbox.id))
        ).scalar_one()
        seeded = _seed_pg_biz_and_admins(db, currency="INR")
        admin = seeded["admin1"]
        biz = seeded["business"]
        bundle = _seed_earning_bundle(
            db,
            business_id=biz.id,
            gross=Decimal("500.00"),
            shipping=Decimal("0.00"),
            commission=Decimal("-50.00"),
            gw_fee=Decimal("0.00"),
        )

        # Legacy approved settlement lacking approved_at / approved_by_user_id (grandfathered by is_legacy=True)
        leg_appr = SellerSettlement(
            business_id=biz.id,
            settlement_number=f"SET-LEG-A-{seeded['uid']}",
            currency="INR",
            gross_amount=Decimal("500.00"),
            commission_amount=Decimal("-50.00"),
            net_payout_amount=Decimal("450.00"),
            status="pending",
            is_legacy=True,
        )
        db.add(leg_appr)
        db.flush()
        for k in ("gross", "commission"):
            db.add(SellerSettlementItem(settlement_id=leg_appr.id, ledger_entry_id=bundle[k].id))
        db.commit()

        # Simulate pre-5A state: direct SQL transition to approved without approved_at on is_legacy=True row
        db.execute(
            text("UPDATE seller_settlements SET status = 'approved' WHERE id = :id"),
            {"id": leg_appr.id},
        )
        db.commit()

        # mark_seller_settlement_paid MUST succeed without failing trigger on null approved_at
        paid_leg = mark_seller_settlement_paid(
            db,
            settlement_id=leg_appr.id,
            actor_user=admin,
            payout_method="neft",
            payout_reference=f"UTR-LEG-{seeded['uid']}",
        )
        assert paid_leg.status == "paid"
        assert paid_leg.is_legacy is True
        assert paid_leg.approved_at is None

        # Legacy paid settlement with no linked settlement_payout cannot be erroneously reversed
        leg_paid_bare = SellerSettlement(
            business_id=biz.id,
            settlement_number=f"SET-LEG-P-{seeded['uid']}",
            currency="INR",
            net_payout_amount=Decimal("100.00"),
            status="paid",
            is_legacy=True,
        )
        db.add(leg_paid_bare)
        db.commit()
        with pytest.raises(SettlementValidationError, match="no associated settlement_payout"):
            reverse_paid_settlement_via_adjustment(
                db, settlement_id=leg_paid_bare.id, reason="Test bare legacy", actor_user=admin
            )
    finally:
        db.rollback()
        db.close()


# =====================================================================
# 2. POSTGRESQL LOCK ORDER & CONCURRENCY RACES (ALL 9 SCENARIOS)
# =====================================================================


def test_postgres_canonical_lock_order_observed_across_operations(
    pg_isolated_session_factory,
):
    pg_engine, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin_outbox_before = db.execute(
            select(func.count(AdminAuditOutbox.id))
        ).scalar_one()
        seeded = _seed_pg_biz_and_admins(db, currency="INR")
        admin = seeded["admin1"]
        biz = seeded["business"]
        _seed_earning_bundle(db, business_id=biz.id)

        rank = {
            "businesses": 1,
            "seller_settlements": 2,
            "seller_ledger_entries": 3,
            "seller_settlement_items": 4,
            "settlement_audit_outbox": 5,
        }
        observed: list[tuple[str, str]] = []

        def _capture_sql(conn, cursor, statement, parameters, context, executemany):
            up = statement.upper()
            if "FOR UPDATE" not in up:
                return
            m = re.search(r"\bFROM\s+([a-z_]+)\b", statement, re.IGNORECASE)
            if m and m.group(1).lower() in rank:
                observed.append((m.group(1).lower(), statement))

        event.listen(pg_engine, "before_cursor_execute", _capture_sql)
        try:
            for op_name, fn in (
                (
                    "create",
                    lambda: create_seller_settlement(
                        db,
                        business_id=biz.id,
                        actor_user=admin,
                        idempotency_key=f"lock-ord-{seeded['uid']}",
                    ),
                ),
            ):
                observed.clear()
                s = fn()
                seq = [rank[tbl] for tbl, _ in observed]
                assert seq == sorted(seq) and 1 in seq and 3 in seq

            for fn in (
                lambda: approve_seller_settlement(db, settlement_id=s.id, actor_user=admin),
                lambda: mark_seller_settlement_paid(
                    db,
                    settlement_id=s.id,
                    actor_user=admin,
                    payout_method="neft",
                    payout_reference=f"UTR-ORD-{seeded['uid']}",
                ),
                lambda: reverse_paid_settlement_via_adjustment(
                    db, settlement_id=s.id, reason="Lock order check", actor_user=admin
                ),
            ):
                observed.clear()
                fn()
                seq = [rank[tbl] for tbl, _ in observed]
                assert seq == sorted(seq) and seq[0] == 1
        finally:
            event.remove(pg_engine, "before_cursor_execute", _capture_sql)
    finally:
        db.rollback()
        db.close()


def test_postgres_concurrent_settlement_creations_distinct_and_identical_idempotency(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        seeded = _seed_pg_biz_and_admins(setup, currency="INR")
        admin1_id = seeded["admin1"].id
        admin2_id = seeded["admin2"].id
        biz_id = seeded["business"].id
        _seed_earning_bundle(setup, business_id=biz_id)
    finally:
        setup.close()

    # Case A: Two concurrent admins creating with DISTINCT idempotency keys for same seller
    b1 = threading.Barrier(2)

    def _create_distinct(actor_id: uuid.UUID, key: str):
        s = SessionLocal()
        try:
            adm = s.get(User, actor_id)
            b1.wait(timeout=5.0)
            res = create_seller_settlement(
                s, business_id=biz_id, actor_user=adm, idempotency_key=key
            )
            return ("ok", res.id)
        except Exception as exc:
            return ("err", type(exc).__name__, str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_create_distinct, admin1_id, f"conc-dist-1-{seeded['uid']}")
        f2 = pool.submit(_create_distinct, admin2_id, f"conc-dist-2-{seeded['uid']}")
        r1, r2 = f1.result(timeout=10.0), f2.result(timeout=10.0)

    outcomes = [r1, r2]
    assert sum(1 for o in outcomes if o[0] == "ok") == 1
    assert sum(1 for o in outcomes if o[0] == "err") == 1
    winner_id = next(o[1] for o in outcomes if o[0] == "ok")

    # Case B: Seed second seller + two concurrent creations with IDENTICAL idempotency key
    setup2 = SessionLocal()
    try:
        seeded2 = _seed_pg_biz_and_admins(setup2, currency="INR")
        biz2_id = seeded2["business"].id
        adm2_a = seeded2["admin1"].id
        adm2_b = seeded2["admin2"].id
        _seed_earning_bundle(setup2, business_id=biz2_id)
    finally:
        setup2.close()

    b2 = threading.Barrier(2)
    shared_key = f"conc-same-{seeded2['uid']}"

    def _create_same(actor_id: uuid.UUID):
        s = SessionLocal()
        try:
            adm = s.get(User, actor_id)
            b2.wait(timeout=5.0)
            res = create_seller_settlement(
                s, business_id=biz2_id, actor_user=adm, idempotency_key=shared_key
            )
            return res.id
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        g1 = pool.submit(_create_same, adm2_a)
        g2 = pool.submit(_create_same, adm2_b)
        id_a, id_b = g1.result(timeout=10.0), g2.result(timeout=10.0)

    assert id_a == id_b

    chk = SessionLocal()
    try:
        assert (
            chk.execute(
                select(func.count(SellerSettlement.id)).where(
                    SellerSettlement.business_id == biz_id
                )
            ).scalar_one()
            == 1
        )
        assert (
            chk.execute(
                select(func.count(SellerSettlement.id)).where(
                    SellerSettlement.business_id == biz2_id
                )
            ).scalar_one()
            == 1
        )
        assert get_seller_balance(chk, business_id=biz_id)["pending_settlement_balance"] == Decimal("930.00")
        assert get_seller_balance(chk, business_id=biz2_id)["pending_settlement_balance"] == Decimal("930.00")
        chk.get(SellerSettlement, winner_id)
    finally:
        chk.close()


def test_postgres_settlement_creation_racing_adjustment_and_compensating_entry(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        seeded = _seed_pg_biz_and_admins(setup, currency="INR")
        biz_id = seeded["business"].id
        adm1_id = seeded["admin1"].id
        adm2_id = seeded["admin2"].id
        bundle = _seed_earning_bundle(setup, business_id=biz_id)  # +930.00
        gw_fee_entry_id = bundle["gateway_fee"].id  # -20.00 -> comp = +20.00
    finally:
        setup.close()

    # Race 1: create_seller_settlement vs post_seller_adjustment (-100.00)
    b1 = threading.Barrier(2)

    def _run_settle():
        s = SessionLocal()
        try:
            adm = s.get(User, adm1_id)
            b1.wait(timeout=5.0)
            res = create_seller_settlement(
                s, business_id=biz_id, actor_user=adm, idempotency_key=f"race-adj-{seeded['uid']}"
            )
            return res.net_payout_amount
        finally:
            s.close()

    def _run_adj():
        s = SessionLocal()
        try:
            adm = s.get(User, adm2_id)
            b1.wait(timeout=5.0)
            post_seller_adjustment(
                s,
                business_id=biz_id,
                amount=Decimal("-100.00"),
                currency="INR",
                description="Penalty during batch creation",
                actor_user=adm,
            )
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_set = pool.submit(_run_settle)
        f_adj = pool.submit(_run_adj)
        settled_net = f_set.result(timeout=10.0)
        f_adj.result(timeout=10.0)

    # Depending on serialization winner: either settled 930 (-100 available) OR settled 830 (0 available).
    # In ALL serializations, total_balance MUST equal 830.00 and available + pending == 830.00!
    chk = SessionLocal()
    try:
        assert settled_net in {Decimal("930.00"), Decimal("830.00")}
        bal = get_seller_balance(chk, business_id=biz_id)
        assert bal["total_balance"] == Decimal("830.00")
        assert bal["available_unsettled_balance"] + bal["pending_settlement_balance"] == Decimal("830.00")
    finally:
        chk.close()

    # Race 2 on fresh seller: create_seller_settlement vs post_compensating_entry
    setup2 = SessionLocal()
    try:
        seeded2 = _seed_pg_biz_and_admins(setup2, currency="INR")
        biz2_id = seeded2["business"].id
        a2_1 = seeded2["admin1"].id
        a2_2 = seeded2["admin2"].id
        b_comp = _seed_earning_bundle(setup2, business_id=biz2_id)  # net 930, gw = -20
        comp_target_id = b_comp["gateway_fee"].id
    finally:
        setup2.close()

    b2 = threading.Barrier(2)

    def _run_settle_2():
        s = SessionLocal()
        try:
            adm = s.get(User, a2_1)
            b2.wait(timeout=5.0)
            return create_seller_settlement(
                s, business_id=biz2_id, actor_user=adm, idempotency_key=f"race-comp-{seeded2['uid']}"
            ).net_payout_amount
        finally:
            s.close()

    def _run_comp():
        s = SessionLocal()
        try:
            adm = s.get(User, a2_2)
            b2.wait(timeout=5.0)
            post_compensating_entry(
                s,
                original_entry_id=comp_target_id,
                reason="Waive fee concurrently",
                actor_user=adm,
            )
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fs = pool.submit(_run_settle_2)
        fc = pool.submit(_run_comp)
        net2 = fs.result(timeout=10.0)
        fc.result(timeout=10.0)

    assert net2 in {Decimal("930.00"), Decimal("950.00")}
    chk2 = SessionLocal()
    try:
        bal2 = get_seller_balance(chk2, business_id=biz2_id)
        assert bal2["total_balance"] == Decimal("950.00")
        assert bal2["available_unsettled_balance"] + bal2["pending_settlement_balance"] == Decimal("950.00")
    finally:
        chk2.close()


def test_postgres_concurrent_approval_failure_and_paid_vs_fail_races(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        seeded = _seed_pg_biz_and_admins(setup, currency="INR")
        biz_id = seeded["business"].id
        a1 = seeded["admin1"].id
        a2 = seeded["admin2"].id
        _seed_earning_bundle(setup, business_id=biz_id)
        s_appr = create_seller_settlement(
            setup, business_id=biz_id, actor_user=seeded["admin1"], idempotency_key=f"appr-race-{seeded['uid']}"
        )
        s_appr_id = s_appr.id

        # Second seller for failure-race & paid-vs-fail tests
        s2 = _seed_pg_biz_and_admins(setup, currency="INR")
        _seed_earning_bundle(setup, business_id=s2["business"].id)
        s_fail_obj = create_seller_settlement(
            setup, business_id=s2["business"].id, actor_user=s2["admin1"], idempotency_key=f"fail-race-{s2['uid']}"
        )
        s_fail_id = s_fail_obj.id
        s2_a1 = s2["admin1"].id
        s2_a2 = s2["admin2"].id

        s3 = _seed_pg_biz_and_admins(setup, currency="INR")
        _seed_earning_bundle(setup, business_id=s3["business"].id)
        s_pvf = create_seller_settlement(
            setup, business_id=s3["business"].id, actor_user=s3["admin1"], idempotency_key=f"pvf-{s3['uid']}"
        )
        approve_seller_settlement(setup, settlement_id=s_pvf.id, actor_user=s3["admin1"])
        s_pvf_id = s_pvf.id
        s3_a1 = s3["admin1"].id
        s3_a2 = s3["admin2"].id
        s3_uid = s3["uid"]
    finally:
        setup.close()

    # 1. Two simultaneous approval attempts
    b_appr = threading.Barrier(2)

    def _appr_worker(uid_actor: uuid.UUID):
        s = SessionLocal()
        try:
            adm = s.get(User, uid_actor)
            b_appr.wait(timeout=5.0)
            res = approve_seller_settlement(s, settlement_id=s_appr_id, actor_user=adm)
            return (res.status, res.version, res.approved_at)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        res_a1 = pool.submit(_appr_worker, a1)
        res_a2 = pool.submit(_appr_worker, a2)
        out_a1, out_a2 = res_a1.result(timeout=10.0), res_a2.result(timeout=10.0)
    assert out_a1[0] == "approved" and out_a2[0] == "approved"
    assert out_a1[1] == 2 and out_a2[1] == 2
    assert out_a1[2] == out_a2[2]

    # 2. Two simultaneous failure attempts
    b_fail = threading.Barrier(2)

    def _fail_worker(uid_actor: uuid.UUID):
        s = SessionLocal()
        try:
            adm = s.get(User, uid_actor)
            b_fail.wait(timeout=5.0)
            res = fail_seller_settlement(
                s, settlement_id=s_fail_id, actor_user=adm, reason="Concurrent failure test"
            )
            return (res.status, res.version, res.failed_at)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        rf1 = pool.submit(_fail_worker, s2_a1)
        rf2 = pool.submit(_fail_worker, s2_a2)
        of1, of2 = rf1.result(timeout=10.0), rf2.result(timeout=10.0)
    assert of1[0] == "failed" and of2[0] == "failed"
    assert of1[1] == 2 and of2[1] == 2
    assert of1[2] == of2[2]

    # 3. Paid transition racing with Failure on same approved settlement
    b_pvf = threading.Barrier(2)
    utr_pvf = f"UTR-PVF-{s3_uid}"

    def _try_pay():
        s = SessionLocal()
        try:
            adm = s.get(User, s3_a1)
            b_pvf.wait(timeout=5.0)
            res = mark_seller_settlement_paid(
                s,
                settlement_id=s_pvf_id,
                actor_user=adm,
                payout_method="neft",
                payout_reference=utr_pvf,
            )
            return ("paid", res.status)
        except SettlementStateError as exc:
            return ("rejected", str(exc))
        finally:
            s.close()

    def _try_fail():
        s = SessionLocal()
        try:
            adm = s.get(User, s3_a2)
            b_pvf.wait(timeout=5.0)
            res = fail_seller_settlement(
                s, settlement_id=s_pvf_id, actor_user=adm, reason="Transfer bounced"
            )
            return ("failed", res.status)
        except SettlementStateError as exc:
            return ("rejected", str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fp = pool.submit(_try_pay)
        ff = pool.submit(_try_fail)
        rp, rf = fp.result(timeout=10.0), ff.result(timeout=10.0)

    assert sorted([rp[0], rf[0]]) in (["paid", "rejected"], ["failed", "rejected"])

    chk = SessionLocal()
    try:
        final_pvf = chk.get(SellerSettlement, s_pvf_id)
        payout_cnt = chk.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.source_type == "settlement",
                SellerLedgerEntry.source_id == s_pvf_id,
                SellerLedgerEntry.entry_type == "settlement_payout",
            )
        ).scalar_one()
        active_items = chk.execute(
            select(func.count(SellerSettlementItem.id)).where(
                SellerSettlementItem.settlement_id == s_pvf_id,
                SellerSettlementItem.is_active.is_(True),
            )
        ).scalar_one()
        if final_pvf.status == "paid":
            assert payout_cnt == 1 and active_items == 4
        else:
            assert final_pvf.status == "failed" and payout_cnt == 0 and active_items == 0
    finally:
        chk.close()


def test_postgres_concurrent_paid_same_utr_and_same_settlement_payout_ledger(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    setup = SessionLocal()
    try:
        s_a = _seed_pg_biz_and_admins(setup, currency="INR")
        s_b = _seed_pg_biz_and_admins(setup, currency="INR")
        _seed_earning_bundle(setup, business_id=s_a["business"].id)
        _seed_earning_bundle(setup, business_id=s_b["business"].id)

        set_a = create_seller_settlement(
            setup, business_id=s_a["business"].id, actor_user=s_a["admin1"], idempotency_key=f"utr-a-{s_a['uid']}"
        )
        approve_seller_settlement(setup, settlement_id=set_a.id, actor_user=s_a["admin1"])
        set_b = create_seller_settlement(
            setup, business_id=s_b["business"].id, actor_user=s_b["admin1"], idempotency_key=f"utr-b-{s_b['uid']}"
        )
        approve_seller_settlement(setup, settlement_id=set_b.id, actor_user=s_b["admin1"])

        # Third seller for concurrent same-settlement mark_paid calls
        s_c = _seed_pg_biz_and_admins(setup, currency="INR")
        _seed_earning_bundle(setup, business_id=s_c["business"].id)
        set_c = create_seller_settlement(
            setup, business_id=s_c["business"].id, actor_user=s_c["admin1"], idempotency_key=f"same-c-{s_c['uid']}"
        )
        approve_seller_settlement(setup, settlement_id=set_c.id, actor_user=s_c["admin1"])

        a_id, b_id, c_id = set_a.id, set_b.id, set_c.id
        aa_id, ba_id = s_a["admin1"].id, s_b["admin1"].id
        ca1_id, ca2_id = s_c["admin1"].id, s_c["admin2"].id
    finally:
        setup.close()

    # 1. Two paid requests across DIFFERENT sellers racing with the SAME normalized UTR
    shared_utr = f"utr-concurrent-{s_a['uid']}"
    b_utr = threading.Barrier(2)

    def _pay_utr(sid: uuid.UUID, adm_id: uuid.UUID, raw_utr: str):
        s = SessionLocal()
        try:
            adm = s.get(User, adm_id)
            b_utr.wait(timeout=5.0)
            res = mark_seller_settlement_paid(
                s,
                settlement_id=sid,
                actor_user=adm,
                payout_method="neft",
                payout_reference=raw_utr,
            )
            return ("ok", sid, res.payout_reference)
        except DuplicatePayoutReferenceError as exc:
            return ("dup_utr", sid, str(exc))
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(_pay_utr, a_id, aa_id, f"  {shared_utr.lower()} ")
        f_b = pool.submit(_pay_utr, b_id, ba_id, f"{shared_utr.upper()}")
        ra, rb = f_a.result(timeout=10.0), f_b.result(timeout=10.0)

    assert sorted([ra[0], rb[0]]) == ["dup_utr", "ok"]
    winner_sid = ra[1] if ra[0] == "ok" else rb[1]
    loser_sid = rb[1] if ra[0] == "ok" else ra[1]

    # 2. Two paid requests concurrently marking the SAME settlement paid
    same_utr = f"UTR-SINGLE-PAY-{s_c['uid']}"
    b_same = threading.Barrier(2)

    def _pay_same_settlement(adm_id: uuid.UUID):
        s = SessionLocal()
        try:
            adm = s.get(User, adm_id)
            b_same.wait(timeout=5.0)
            res = mark_seller_settlement_paid(
                s,
                settlement_id=c_id,
                actor_user=adm,
                payout_method="imps",
                payout_reference=same_utr,
            )
            return (res.status, res.version)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fc1 = pool.submit(_pay_same_settlement, ca1_id)
        fc2 = pool.submit(_pay_same_settlement, ca2_id)
        rc1, rc2 = fc1.result(timeout=10.0), fc2.result(timeout=10.0)

    assert rc1 == ("paid", 3) and rc2 == ("paid", 3)

    chk = SessionLocal()
    try:
        assert chk.get(SellerSettlement, winner_sid).status == "paid"
        loser_obj = chk.get(SellerSettlement, loser_sid)
        assert loser_obj.status == "approved"
        assert loser_obj.payout_reference is None

        # Zero payout entry created for loser; strictly 1 payout entry each for winner and set_c
        assert (
            chk.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.source_type == "settlement",
                    SellerLedgerEntry.source_id == loser_sid,
                    SellerLedgerEntry.entry_type == "settlement_payout",
                )
            ).scalar_one()
            == 0
        )
        assert (
            chk.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.source_type == "settlement",
                    SellerLedgerEntry.source_id == winner_sid,
                    SellerLedgerEntry.entry_type == "settlement_payout",
                )
            ).scalar_one()
            == 1
        )
        assert (
            chk.execute(
                select(func.count(SellerLedgerEntry.id)).where(
                    SellerLedgerEntry.source_type == "settlement",
                    SellerLedgerEntry.source_id == c_id,
                    SellerLedgerEntry.entry_type == "settlement_payout",
                )
            ).scalar_one()
            == 1
        )
    finally:
        chk.close()

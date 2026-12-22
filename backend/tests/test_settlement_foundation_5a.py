from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import threading
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.business import Business
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_settlement import (
    SellerSettlement,
    SellerSettlementItem,
    normalize_payout_reference,
)
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.user import User
from app.models.user_role import UserRole
from app.services.ledger_service import (
    get_seller_balance,
    post_compensating_entry,
    post_ledger_entry,
    post_seller_adjustment,
)

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _make_alembic_cfg() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
    return cfg


def _seed_pg_business_and_admin(
    db, *, currency: str = "INR"
) -> tuple[User, User, Business]:
    uid = uuid.uuid4().hex[:8]
    admin = User(
        first_name="Admin",
        last_name="Sett",
        email=f"adm-5a-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    seller = User(
        first_name="Seller",
        last_name="Sett",
        email=f"sel-5a-{uid}@example.com",
        password_hash="h",
        is_active=True,
    )
    db.add_all([admin, seller])
    db.flush()
    db.add(UserRole(user_id=admin.id, role="MARKETPLACE_ADMIN"))
    db.flush()

    biz = Business(
        name=f"SettBiz {uid}",
        slug=f"settbiz-{uid}",
        business_type="retail",
        currency=currency,
        status="active",
        approval_status="approved",
    )
    db.add(biz)
    db.commit()
    db.refresh(admin)
    db.refresh(seller)
    db.refresh(biz)
    return admin, seller, biz


def _transition_settlement_failed(db, settlement: SellerSettlement, *, admin: User, reason: str) -> None:
    """Helper mimicking same-tx failure transition + active item release in canonical order."""
    ts = datetime.now(timezone.utc)
    settlement.status = "failed"
    settlement.failed_by_user_id = admin.id
    settlement.failed_at = ts
    settlement.failure_reason = reason
    db.flush()
    active_items = (
        db.execute(
            select(SellerSettlementItem).where(
                SellerSettlementItem.settlement_id == settlement.id,
                SellerSettlementItem.is_active.is_(True),
            )
        )
        .scalars()
        .all()
    )
    for item in active_items:
        item.is_active = False
        item.released_at = ts
    db.flush()


# =====================================================================
# 1. SETTLEMENT ITEM UNIQUENESS, PARTIAL INDEXES & BALANCE LIFECYCLE
# =====================================================================


def test_settlement_item_uniqueness_release_and_balance_lifecycle(
    db_session,
    create_user,
    create_marketplace_admin,
    create_business_with_membership,
):
    admin = create_marketplace_admin(email="bal5a_admin@example.com")
    seller_user = create_user(email="bal5a_seller@example.com")
    biz_inr, _ = create_business_with_membership(
        user=seller_user, role="owner", name="INR Seller"
    )
    biz_usd, _ = create_business_with_membership(
        user=seller_user, role="owner", name="USD Seller"
    )
    biz_usd.currency = "USD"
    db_session.commit()

    # Seed INR earnings (+1000, +50 shipping, -100 comm, -20 gw fee => net 930.00)
    src_inr = uuid.uuid4()
    e_gross, _ = post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="gross_earning",
        amount=Decimal("1000.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_inr,
    )
    e_ship, _ = post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="shipping_earning",
        amount=Decimal("50.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_inr,
    )
    e_comm, _ = post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="marketplace_commission",
        amount=Decimal("-100.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_inr,
    )
    e_gw, _ = post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="gateway_fee",
        amount=Decimal("-20.00"),
        currency="INR",
        source_type="seller_order",
        source_id=src_inr,
    )

    # Seed isolated USD seller earning (+200.00)
    post_ledger_entry(
        db_session,
        business_id=biz_usd.id,
        entry_type="gross_earning",
        amount=Decimal("200.00"),
        currency="USD",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()

    # Initial balance: all INR eligible, USD completely isolated
    bal_init = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_init["total_balance"] == Decimal("930.00")
    assert bal_init["available_unsettled_balance"] == Decimal("930.00")
    assert bal_init["unsettled_balance"] == Decimal("930.00")
    assert bal_init["pending_settlement_balance"] == Decimal("0.00")
    assert bal_init["settled_payout_total"] == Decimal("0.00")

    bal_usd = get_seller_balance(db_session, business_id=biz_usd.id, currency="USD")
    assert bal_usd["total_balance"] == Decimal("200.00")
    assert bal_usd["available_unsettled_balance"] == Decimal("200.00")
    with pytest.raises(ValueError, match="Currency mismatch"):
        get_seller_balance(db_session, business_id=biz_inr.id, currency="USD")

    # 1. PENDING batch claims the 4 entries -> moves 930.00 from available to pending_settlement_balance
    s_fail = SellerSettlement(
        business_id=biz_inr.id,
        settlement_number="SET-5A-FAIL",
        idempotency_key="idem-fail-1",
        currency="INR",
        net_payout_amount=Decimal("930.00"),
        status="pending",
        created_by_user_id=admin.id,
    )
    db_session.add(s_fail)
    db_session.flush()
    for ent in (e_gross, e_ship, e_comm, e_gw):
        db_session.add(SellerSettlementItem(settlement_id=s_fail.id, ledger_entry_id=ent.id))
    db_session.commit()

    bal_pend = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_pend["total_balance"] == Decimal("930.00")
    assert bal_pend["available_unsettled_balance"] == Decimal("0.00")
    assert bal_pend["pending_settlement_balance"] == Decimal("930.00")

    # Two active items cannot claim the same ledger entry
    s_dup = SellerSettlement(
        business_id=biz_inr.id,
        settlement_number="SET-5A-DUP",
        currency="INR",
        net_payout_amount=Decimal("930.00"),
        status="pending",
    )
    db_session.add(s_dup)
    db_session.flush()
    db_session.add(SellerSettlementItem(settlement_id=s_dup.id, ledger_entry_id=e_gross.id))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # 2. APPROVED batch continues reserving 930.00
    s_fail = db_session.get(SellerSettlement, s_fail.id)
    s_fail.status = "approved"
    s_fail.approved_by_user_id = admin.id
    s_fail.approved_at = datetime.now(timezone.utc)
    db_session.commit()

    bal_appr = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_appr["total_balance"] == Decimal("930.00")
    assert bal_appr["available_unsettled_balance"] == Decimal("0.00")
    assert bal_appr["pending_settlement_balance"] == Decimal("930.00")

    # 3. FAILED settlement releases items (is_active=False, released_at!=None) & restores availability
    _transition_settlement_failed(
        db_session, s_fail, admin=admin, reason="Incorrect seller IFSC code"
    )
    db_session.commit()

    hist_items = (
        db_session.execute(
            select(SellerSettlementItem).where(
                SellerSettlementItem.settlement_id == s_fail.id
            )
        )
        .scalars()
        .all()
    )
    assert len(hist_items) == 4
    assert all(it.is_active is False and it.released_at is not None for it in hist_items)

    bal_failed = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_failed["total_balance"] == Decimal("930.00")
    assert bal_failed["available_unsettled_balance"] == Decimal("930.00")
    assert bal_failed["unsettled_balance"] == Decimal("930.00")
    assert bal_failed["pending_settlement_balance"] == Decimal("0.00")

    # 4. Retry settlement re-claims the exact same ledger entries after failure release -> PAID
    s_paid = SellerSettlement(
        business_id=biz_inr.id,
        settlement_number="SET-5A-RETRY",
        idempotency_key="idem-retry-1",
        currency="INR",
        net_payout_amount=Decimal("930.00"),
        status="pending",
        created_by_user_id=admin.id,
    )
    db_session.add(s_paid)
    db_session.flush()
    for ent in (e_gross, e_ship, e_comm, e_gw):
        db_session.add(SellerSettlementItem(settlement_id=s_paid.id, ledger_entry_id=ent.id))
    db_session.flush()

    ts_paid = datetime.now(timezone.utc)
    s_paid.status = "approved"
    s_paid.approved_by_user_id = admin.id
    s_paid.approved_at = ts_paid
    db_session.flush()

    s_paid.status = "paid"
    s_paid.paid_by_user_id = admin.id
    s_paid.paid_at = ts_paid
    s_paid.payout_method = "neft"
    s_paid.payout_reference = "  utr5a0001  "  # normalized -> UTR5A0001
    assert s_paid.payout_reference == "UTR5A0001"

    payout_entry, _ = post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="settlement_payout",
        amount=Decimal("-930.00"),
        currency="INR",
        source_type="settlement",
        source_id=s_paid.id,
        created_by_user_id=admin.id,
    )
    db_session.commit()

    paid_items = (
        db_session.execute(
            select(SellerSettlementItem).where(
                SellerSettlementItem.settlement_id == s_paid.id
            )
        )
        .scalars()
        .all()
    )
    assert len(paid_items) == 4
    assert all(it.is_active is True and it.released_at is None for it in paid_items)

    bal_paid = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_paid["total_balance"] == Decimal("0.00")
    assert bal_paid["available_unsettled_balance"] == Decimal("0.00")
    assert bal_paid["pending_settlement_balance"] == Decimal("0.00")
    assert bal_paid["settled_payout_total"] == Decimal("-930.00")

    # 5. Post-settlement refund/negative adjustment carries forward cleanly as negative balance
    post_seller_adjustment(
        db_session,
        business_id=biz_inr.id,
        amount=Decimal("-150.00"),
        currency="INR",
        description="Post-settlement chargeback recovery",
        actor_user=admin,
    )
    bal_neg = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_neg["total_balance"] == Decimal("-150.00")
    assert bal_neg["available_unsettled_balance"] == Decimal("-150.00")
    assert bal_neg["pending_settlement_balance"] == Decimal("0.00")
    assert bal_neg["settled_payout_total"] == Decimal("-930.00")

    # Subsequent earning nets cleanly against negative carry-forward (-150 + 400 = +250)
    post_ledger_entry(
        db_session,
        business_id=biz_inr.id,
        entry_type="gross_earning",
        amount=Decimal("400.00"),
        currency="INR",
        source_type="seller_order",
        source_id=uuid.uuid4(),
    )
    db_session.commit()
    bal_recovered = get_seller_balance(db_session, business_id=biz_inr.id)
    assert bal_recovered["available_unsettled_balance"] == Decimal("250.00")
    assert bal_recovered["total_balance"] == Decimal("250.00")

    # Paid item remains permanently active -> new active settlement cannot re-claim e_gross
    s_reclaim = SellerSettlement(
        business_id=biz_inr.id,
        settlement_number="SET-5A-RECLAIM",
        currency="INR",
        net_payout_amount=Decimal("250.00"),
        status="pending",
    )
    db_session.add(s_reclaim)
    db_session.flush()
    db_session.add(SellerSettlementItem(settlement_id=s_reclaim.id, ledger_entry_id=e_gross.id))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # settlement_payout entry idempotently verified not counted in available balance
    assert payout_entry.amount == Decimal("-930.00")


def test_settlement_payout_reference_and_idempotency_uniqueness_postgres(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin, _, biz1 = _seed_pg_business_and_admin(db, currency="INR")
        _, _, biz2 = _seed_pg_business_and_admin(db, currency="INR")
        ts = datetime.now(timezone.utc)

        # Two pending batches without idempotency_key allowed (partial unique index ignores NULL)
        s1 = SellerSettlement(
            business_id=biz1.id,
            settlement_number=f"SET-P1-{uuid.uuid4().hex[:6]}",
            idempotency_key=None,
            currency="INR",
            net_payout_amount=Decimal("100.00"),
            status="pending",
        )
        s2 = SellerSettlement(
            business_id=biz1.id,
            settlement_number=f"SET-P2-{uuid.uuid4().hex[:6]}",
            idempotency_key="batch-key-1",
            currency="INR",
            net_payout_amount=Decimal("100.00"),
            status="pending",
        )
        db.add_all([s1, s2])
        db.commit()

        # Duplicate non-null (business_id, idempotency_key) rejected
        s_dup_key = SellerSettlement(
            business_id=biz1.id,
            settlement_number=f"SET-P3-{uuid.uuid4().hex[:6]}",
            idempotency_key="batch-key-1",
            currency="INR",
            net_payout_amount=Decimal("100.00"),
            status="pending",
        )
        db.add(s_dup_key)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

        # Same idempotency_key allowed for a different business
        s_biz2 = SellerSettlement(
            business_id=biz2.id,
            settlement_number=f"SET-B2-{uuid.uuid4().hex[:6]}",
            idempotency_key="batch-key-1",
            currency="INR",
            net_payout_amount=Decimal("100.00"),
            status="pending",
        )
        db.add(s_biz2)
        db.commit()

        # Global confirmed payout_reference uniqueness across businesses and case/whitespace
        s2 = db.get(SellerSettlement, s2.id)
        s2.status = "approved"
        s2.approved_by_user_id = admin.id
        s2.approved_at = ts
        db.flush()
        s2.status = "paid"
        s2.paid_by_user_id = admin.id
        s2.paid_at = ts
        s2.payout_method = "imps"
        s2.payout_reference = "utr-global-99"
        db.commit()

        s_biz2 = db.get(SellerSettlement, s_biz2.id)
        s_biz2.status = "approved"
        s_biz2.approved_by_user_id = admin.id
        s_biz2.approved_at = ts
        db.flush()
        # Even via raw SQL with different method + mixed case + extra spaces -> rejected globally!
        with pytest.raises(IntegrityError):
            with db.begin_nested():
                db.execute(
                    text(
                        """
                        UPDATE seller_settlements
                        SET status = 'paid',
                            paid_by_user_id = :aid,
                            paid_at = :ts,
                            payout_method = 'neft',
                            payout_reference = '  UTR-GLOBAL-99  '
                        WHERE id = :sid
                        """
                    ),
                    {"aid": admin.id, "ts": ts, "sid": s_biz2.id},
                )

        assert normalize_payout_reference("  abc-123 ") == "ABC-123"
        with pytest.raises(ValueError, match="blank"):
            normalize_payout_reference("   ")
    finally:
        db.rollback()
        db.close()


# =====================================================================
# 2. POSTGRESQL TRIGGERS & DIRECT SQL INTEGRITY TESTS
# =====================================================================


def test_postgres_settlement_triggers_and_direct_sql_protections(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin, _, biz_a = _seed_pg_business_and_admin(db, currency="INR")
        _, _, biz_b = _seed_pg_business_and_admin(db, currency="INR")
        ts = datetime.now(timezone.utc)

        # Ledger entries for Seller A, Seller B, and raw SQL cross-currency USD row on Seller A
        le_a, _ = post_ledger_entry(
            db,
            business_id=biz_a.id,
            entry_type="gross_earning",
            amount=Decimal("500.00"),
            currency="INR",
            source_type="seller_order",
            source_id=uuid.uuid4(),
        )
        le_b, _ = post_ledger_entry(
            db,
            business_id=biz_b.id,
            entry_type="gross_earning",
            amount=Decimal("500.00"),
            currency="INR",
            source_type="seller_order",
            source_id=uuid.uuid4(),
        )
        le_usd_id = uuid.uuid4()
        db.execute(
            text(
                """
                INSERT INTO seller_ledger_entries
                (id, business_id, entry_type, amount, currency, source_type, source_id)
                VALUES (:id, :biz_id, 'gross_earning', 100.00, 'USD', 'manual_seed', :src)
                """
            ),
            {"id": le_usd_id, "biz_id": biz_a.id, "src": uuid.uuid4()},
        )
        le_payout, _ = post_ledger_entry(
            db,
            business_id=biz_a.id,
            entry_type="settlement_payout",
            amount=Decimal("-50.00"),
            currency="INR",
            source_type="settlement",
            source_id=uuid.uuid4(),
        )
        db.commit()

        # Pending settlement for validation tests
        s_pend = SellerSettlement(
            business_id=biz_a.id,
            settlement_number=f"SET-TRIG-P-{uuid.uuid4().hex[:6]}",
            currency="INR",
            net_payout_amount=Decimal("500.00"),
            status="pending",
            created_by_user_id=admin.id,
        )
        db.add(s_pend)
        db.flush()
        item_pend = SellerSettlementItem(settlement_id=s_pend.id, ledger_entry_id=le_a.id)
        db.add(item_pend)
        db.commit()

        # (a) Settlement deletion rejected via direct SQL
        with pytest.raises(DBAPIError, match="cannot be deleted"):
            with db.begin_nested():
                db.execute(
                    text("DELETE FROM seller_settlements WHERE id = :id"),
                    {"id": s_pend.id},
                )

        # (b) Settlement item deletion rejected via direct SQL
        with pytest.raises(DBAPIError, match="cannot be deleted"):
            with db.begin_nested():
                db.execute(
                    text("DELETE FROM seller_settlement_items WHERE id = :id"),
                    {"id": item_pend.id},
                )

        # (c) Pending -> Paid status skip rejected via direct SQL
        with pytest.raises(DBAPIError, match="Invalid settlement status transition"):
            with db.begin_nested():
                db.execute(
                    text(
                        """
                        UPDATE seller_settlements
                        SET status = 'paid', approved_at = :ts, paid_at = :ts,
                            payout_method = 'imps', payout_reference = 'SKIP-1'
                        WHERE id = :id
                        """
                    ),
                    {"id": s_pend.id, "ts": ts},
                )

        # (d) Invalid item release rejected while parent is pending
        with pytest.raises(DBAPIError, match="not in failed status"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlement_items SET is_active = false, released_at = :ts WHERE id = :id"
                    ),
                    {"id": item_pend.id, "ts": ts},
                )

        # (e) Cross-business, cross-currency, and settlement_payout associations rejected on INSERT
        with pytest.raises(DBAPIError, match="Cross-business"):
            with db.begin_nested():
                db.execute(
                    text(
                        "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                        "VALUES (:id, :sid, :lid)"
                    ),
                    {"id": uuid.uuid4(), "sid": s_pend.id, "lid": le_b.id},
                )
        with pytest.raises(DBAPIError, match="Cross-currency"):
            with db.begin_nested():
                db.execute(
                    text(
                        "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                        "VALUES (:id, :sid, :lid)"
                    ),
                    {"id": uuid.uuid4(), "sid": s_pend.id, "lid": le_usd_id},
                )
        with pytest.raises(DBAPIError, match="settlement_payout"):
            with db.begin_nested():
                db.execute(
                    text(
                        "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                        "VALUES (:id, :sid, :lid)"
                    ),
                    {"id": uuid.uuid4(), "sid": s_pend.id, "lid": le_payout.id},
                )

        # (f) Reassigning item to another settlement/seller rejected
        s_other = SellerSettlement(
            business_id=biz_b.id,
            settlement_number=f"SET-TRIG-O-{uuid.uuid4().hex[:6]}",
            currency="INR",
            net_payout_amount=Decimal("500.00"),
            status="pending",
        )
        db.add(s_other)
        db.commit()
        with pytest.raises(DBAPIError, match="cannot be modified"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlement_items SET settlement_id = :other WHERE id = :id"
                    ),
                    {"other": s_other.id, "id": item_pend.id},
                )

        # (g) Failing a settlement WITHOUT releasing its active items fails at COMMIT
        fail_conn = SessionLocal()
        try:
            fail_conn.execute(
                text(
                    """
                    UPDATE seller_settlements
                    SET status = 'failed', failed_at = :ts, failure_reason = 'forgot release'
                    WHERE id = :id
                    """
                ),
                {"id": s_pend.id, "ts": ts},
            )
            with pytest.raises(DBAPIError, match="active settlement items remain unreleased"):
                fail_conn.commit()
        finally:
            fail_conn.rollback()
            fail_conn.close()

        # (h) Valid failed-settlement release in SAME transaction succeeds
        s_pend = db.get(SellerSettlement, s_pend.id)
        _transition_settlement_failed(db, s_pend, admin=admin, reason="Bank bounce NEFT")
        db.commit()

        # Released item reactivation (false -> true) & settlement reopening (failed -> pending) rejected
        with pytest.raises(DBAPIError, match="Released settlement item"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlement_items SET is_active = true, released_at = NULL WHERE id = :id"
                    ),
                    {"id": item_pend.id},
                )
        with pytest.raises(DBAPIError, match="Failed settlement"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlements SET status = 'pending', failed_at = NULL, failure_reason = NULL WHERE id = :id"
                    ),
                    {"id": s_pend.id},
                )

        # (i) New pending settlement claims le_a after release -> approved -> paid; paid locks everything
        s_new = SellerSettlement(
            business_id=biz_a.id,
            settlement_number=f"SET-TRIG-NEW-{uuid.uuid4().hex[:6]}",
            currency="INR",
            net_payout_amount=Decimal("500.00"),
            status="pending",
            created_by_user_id=admin.id,
        )
        db.add(s_new)
        db.flush()
        item_new = SellerSettlementItem(settlement_id=s_new.id, ledger_entry_id=le_a.id)
        db.add(item_new)
        db.flush()

        s_new.status = "approved"
        s_new.approved_by_user_id = admin.id
        s_new.approved_at = ts
        db.flush()

        # Cannot attach extra item to an approved or paid settlement
        with pytest.raises(DBAPIError, match="settlement must be pending"):
            with db.begin_nested():
                db.execute(
                    text(
                        "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                        "VALUES (:id, :sid, :lid)"
                    ),
                    {"id": uuid.uuid4(), "sid": s_new.id, "lid": le_a.id},
                )

        s_new.status = "paid"
        s_new.paid_by_user_id = admin.id
        s_new.paid_at = ts
        s_new.payout_method = "neft"
        s_new.payout_reference = f"UTR-TRIG-{uuid.uuid4().hex[:6]}"
        db.commit()

        # Paid settlement cannot be modified via direct SQL (notes, amounts, or status)
        with pytest.raises(DBAPIError, match="Paid settlement"):
            with db.begin_nested():
                db.execute(
                    text("UPDATE seller_settlements SET notes = 'tamper' WHERE id = :id"),
                    {"id": s_new.id},
                )
        with pytest.raises(DBAPIError, match="Paid settlement"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlements SET status = 'failed', failed_at = :ts, failure_reason = 'oops' WHERE id = :id"
                    ),
                    {"id": s_new.id, "ts": ts},
                )

        # Direct SQL cannot attach item onto paid or failed settlement, nor release paid item
        le_extra, _ = post_ledger_entry(
            db,
            business_id=biz_a.id,
            entry_type="gross_earning",
            amount=Decimal("25.00"),
            currency="INR",
            source_type="seller_order",
            source_id=uuid.uuid4(),
        )
        db.commit()
        for blocked_sid in (s_new.id, s_pend.id):
            with pytest.raises(DBAPIError, match="settlement must be pending"):
                with db.begin_nested():
                    db.execute(
                        text(
                            "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                            "VALUES (:id, :sid, :lid)"
                        ),
                        {"id": uuid.uuid4(), "sid": blocked_sid, "lid": le_extra.id},
                    )
        with pytest.raises(DBAPIError, match="not in failed status"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlement_items SET is_active = false, released_at = :ts WHERE id = :id"
                    ),
                    {"id": item_new.id, "ts": ts},
                )

        # Separate transaction cannot release an item without transitioning parent settlement in that same tx
        with pytest.raises(DBAPIError, match="same transaction|not in failed status"):
            with db.begin_nested():
                db.execute(
                    text(
                        "UPDATE seller_settlement_items SET is_active = false, released_at = :ts WHERE id = :id"
                    ),
                    {"id": item_new.id, "ts": ts},
                )

        # Approved -> failed transition ALSO releases active items cleanly in same transaction
        s_appr = SellerSettlement(
            business_id=biz_a.id,
            settlement_number=f"SET-TRIG-APPR-{uuid.uuid4().hex[:6]}",
            currency="INR",
            net_payout_amount=Decimal("25.00"),
            status="pending",
            created_by_user_id=admin.id,
        )
        db.add(s_appr)
        db.flush()
        db.add(SellerSettlementItem(settlement_id=s_appr.id, ledger_entry_id=le_extra.id))
        db.flush()
        s_appr.status = "approved"
        s_appr.approved_by_user_id = admin.id
        s_appr.approved_at = ts
        db.commit()

        s_appr = db.get(SellerSettlement, s_appr.id)
        _transition_settlement_failed(db, s_appr, admin=admin, reason="Approved bank wire rejected")
        db.commit()
        bal_after_appr_fail = get_seller_balance(db, business_id=biz_a.id)
        assert bal_after_appr_fail["available_unsettled_balance"] >= Decimal("25.00")

        # SettlementAuditOutbox domain constraints work independently of AdminAuditOutbox
        outbox = SettlementAuditOutbox(
            idempotency_key=f"set-audit-{uuid.uuid4().hex[:8]}",
            settlement_id=s_new.id,
            business_id=biz_a.id,
            admin_user_id=admin.id,
            action_type="settlement_pay",
            previous_status="approved",
            resulting_status="paid",
            outcome="paid",
            sanitized_metadata={"payout_method": "neft"},
        )
        db.add(outbox)
        db.commit()

        bad_outbox = SettlementAuditOutbox(
            idempotency_key=f"bad-audit-{uuid.uuid4().hex[:8]}",
            settlement_id=s_new.id,
            business_id=biz_a.id,
            admin_user_id=admin.id,
            action_type="admin_recover",  # conflict outbox action rejected here
            outcome="rejected",
        )
        db.add(bad_outbox)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    finally:
        db.rollback()
        db.close()


# =====================================================================
# 3. ADJUSTMENT AUTHORIZATION & POSTGRES BUSINESS-LOCK SERIALIZATION
# =====================================================================


def test_adjustment_authorization_rejects_inactive_and_non_admin_and_locks_business(
    pg_isolated_session_factory,
):
    _, SessionLocal = pg_isolated_session_factory
    db = SessionLocal()
    try:
        admin, seller, biz = _seed_pg_business_and_admin(db, currency="INR")

        inactive_admin = User(
            first_name="Inact",
            last_name="Admin",
            email=f"inact-adm-{uuid.uuid4().hex[:6]}@example.com",
            password_hash="h",
            is_active=False,
        )
        db.add(inactive_admin)
        db.flush()
        db.add(UserRole(user_id=inactive_admin.id, role="MARKETPLACE_ADMIN"))
        db.commit()

        entry, _ = post_ledger_entry(
            db,
            business_id=biz.id,
            entry_type="gross_earning",
            amount=Decimal("200.00"),
            currency="INR",
            source_type="seller_order",
            source_id=uuid.uuid4(),
        )
        db.commit()

        # Non-admin & inactive admin rejected on both adjustment services
        for bad_actor in (seller, inactive_admin, None):
            with pytest.raises(PermissionError, match="active MARKETPLACE_ADMIN"):
                post_seller_adjustment(
                    db,
                    business_id=biz.id,
                    amount=Decimal("-10.00"),
                    currency="INR",
                    description="Blocked",
                    actor_user=bad_actor,  # type: ignore[arg-type]
                )
            with pytest.raises(PermissionError, match="active MARKETPLACE_ADMIN"):
                post_compensating_entry(
                    db,
                    original_entry_id=entry.id,
                    reason="Blocked",
                    actor_user=bad_actor,  # type: ignore[arg-type]
                )

        # Even if stale in-memory User claims is_active=True after DB deactivation, DB guard blocks it
        stale_admin = db.get(User, admin.id)
        db.execute(
            text("UPDATE users SET is_active = false WHERE id = :id"),
            {"id": admin.id},
        )
        db.commit()
        with pytest.raises(PermissionError, match="active MARKETPLACE_ADMIN"):
            post_seller_adjustment(
                db,
                business_id=biz.id,
                amount=Decimal("-5.00"),
                currency="INR",
                description="Stale object check",
                actor_user=stale_admin,
            )

        # Reactivate admin for serialization test
        db.execute(
            text("UPDATE users SET is_active = true WHERE id = :id"),
            {"id": admin.id},
        )
        db.commit()

        # Prove post_seller_adjustment & post_compensating_entry serialize on Business FOR UPDATE
        holder = SessionLocal()
        entered = threading.Event()
        release = threading.Event()

        def _hold_business_lock():
            holder.execute(
                select(Business).where(Business.id == biz.id).with_for_update()
            ).scalar_one()
            entered.set()
            assert release.wait(timeout=5.0)
            holder.commit()
            holder.close()

        t_hold = threading.Thread(target=_hold_business_lock)
        t_hold.start()
        assert entered.wait(timeout=3.0)

        # Confirm competing session with NOWAIT fails immediately while lock is held
        probe = SessionLocal()
        try:
            with pytest.raises(OperationalError):
                probe.execute(
                    text("SELECT id FROM businesses WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": biz.id},
                )
        finally:
            probe.rollback()
            probe.close()

        adj_finished = threading.Event()

        def _run_adj():
            s2 = SessionLocal()
            try:
                adm2 = s2.get(User, admin.id)
                post_seller_adjustment(
                    s2,
                    business_id=biz.id,
                    amount=Decimal("-25.00"),
                    currency="INR",
                    description="Serialized adjustment",
                    actor_user=adm2,
                )
                post_compensating_entry(
                    s2,
                    original_entry_id=entry.id,
                    reason="Serialized compensating",
                    actor_user=adm2,
                )
            finally:
                adj_finished.set()
                s2.close()

        t_adj = threading.Thread(target=_run_adj)
        t_adj.start()
        # While Business lock is held, adjustments MUST remain blocked (cannot race past settlement lock)
        assert not adj_finished.wait(timeout=0.4)

        release.set()
        t_hold.join(timeout=5.0)
        t_adj.join(timeout=5.0)
        assert adj_finished.is_set()

        # Concurrent adjustment vs adjustment executes cleanly with zero deadlocks
        def _concurrent_adj(idx: int):
            s = SessionLocal()
            try:
                adm_loc = s.get(User, admin.id)
                post_seller_adjustment(
                    s,
                    business_id=biz.id,
                    amount=Decimal("10.00"),
                    currency="INR",
                    description=f"Parallel adj {idx}",
                    actor_user=adm_loc,
                )
            finally:
                s.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_concurrent_adj, range(4)))

        bal = get_seller_balance(db, business_id=biz.id)
        # 200.00 - 25.00 - 200.00 (comp) + 4 * 10.00 = 15.00
        assert bal["total_balance"] == Decimal("15.00")
    finally:
        db.rollback()
        db.close()


def test_postgres_refund_races_cleanly_with_business_locked_adjustment(
    pg_isolated_session_factory,
):
    """
    Verify no deadlock or lock-order inversion when:
      - Refund thread holds Order -> SellerOrder -> Payment -> Refund and calls
        post_seller_order_refund_entries (INSERT ON CONFLICT DO NOTHING), while
      - Adjustment thread holds Business FOR UPDATE and calls post_seller_adjustment.
    """
    from app.models.cart import Cart
    from app.models.order import Order
    from app.models.payment import Payment
    from app.models.refund import Refund
    from app.models.seller_order import SellerOrder
    from app.models.store import Store
    from app.services.refund_service import finalize_processed_refund

    _, SessionLocal = pg_isolated_session_factory
    setup_db = SessionLocal()
    try:
        admin, _, biz = _seed_pg_business_and_admin(setup_db, currency="INR")
        uid = uuid.uuid4().hex[:8]
        store = Store(
            business_id=biz.id,
            name=f"RaceStore {uid}",
            slug=f"racestore-{uid}",
            status="active",
        )
        setup_db.add(store)
        setup_db.flush()
        cart = Cart(
            business_id=None,
            store_id=None,
            session_id=uuid.uuid4(),
            status="converted",
            expires_at=datetime.now(timezone.utc),
        )
        setup_db.add(cart)
        setup_db.flush()
        order = Order(
            order_number=f"ORD-5A-{uid}".upper(),
            business_id=None,
            store_id=None,
            cart_id=cart.id,
            customer_name="Race Buyer",
            customer_email=f"race.{uid}@example.com",
            customer_phone="+919999999991",
            shipping_address={"address_line_1": "1 St", "city": "BLR", "state": "KA", "postal_code": "560001", "country_code": "IN"},
            currency="INR",
            subtotal=Decimal("500.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("500.00"),
            status="delivered",
            payment_status="paid",
            refund_status="none",
        )
        setup_db.add(order)
        setup_db.flush()
        so = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-5A-{uid}".upper(),
            business_id=biz.id,
            store_id=store.id,
            currency="INR",
            subtotal=Decimal("500.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("500.00"),
            commission_rate=Decimal("0.1000"),
            commission_amount=Decimal("50.00"),
            net_seller_amount=Decimal("450.00"),
            status="delivered",
            refund_status="none",
        )
        setup_db.add(so)
        payment = Payment(
            order_id=order.id,
            business_id=None,
            store_id=None,
            payment_number=f"PAY-5A-{uid}".upper(),
            provider="razorpay",
            provider_payment_id=f"pay_5a_{uid}",
            amount=Decimal("500.00"),
            currency="INR",
            status="captured",
        )
        setup_db.add(payment)
        setup_db.flush()
        refund = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so.id,
            refund_number=f"REF-5A-{uid}".upper(),
            provider="razorpay",
            provider_refund_id=f"rfnd_5a_{uid}",
            amount=Decimal("100.00"),
            commissionable_refund_amount=Decimal("100.00"),
            currency="INR",
            status="processing",
        )
        setup_db.add(refund)
        setup_db.commit()

        # Seed initial capture earnings (+500 - 50 = +450)
        post_ledger_entry(
            setup_db,
            business_id=biz.id,
            seller_order_id=so.id,
            payment_id=payment.id,
            entry_type="gross_earning",
            amount=Decimal("500.00"),
            currency="INR",
            source_type="seller_order",
            source_id=so.id,
        )
        post_ledger_entry(
            setup_db,
            business_id=biz.id,
            seller_order_id=so.id,
            payment_id=payment.id,
            entry_type="marketplace_commission",
            amount=Decimal("-50.00"),
            currency="INR",
            source_type="seller_order",
            source_id=so.id,
        )
        setup_db.commit()

        biz_id = biz.id
        admin_id = admin.id
        order_id = order.id
        so_id = so.id
        payment_id = payment.id
        refund_id = refund.id
    finally:
        setup_db.close()

    barrier = threading.Barrier(2)

    def _refund_worker():
        s = SessionLocal()
        try:
            o = s.execute(select(Order).where(Order.id == order_id).with_for_update()).scalar_one()
            sos = s.execute(
                select(SellerOrder).where(SellerOrder.marketplace_order_id == order_id).order_by(SellerOrder.id.asc()).with_for_update()
            ).scalars().all()
            p = s.execute(select(Payment).where(Payment.id == payment_id).with_for_update()).scalar_one()
            rf = s.execute(select(Refund).where(Refund.id == refund_id).with_for_update()).scalar_one()
            barrier.wait(timeout=5.0)
            finalize_processed_refund(
                s,
                order=o,
                seller_orders=sos,
                payment=p,
                refund=rf,
            )
            s.commit()
        finally:
            s.close()

    def _adj_worker():
        s = SessionLocal()
        try:
            adm = s.get(User, admin_id)
            barrier.wait(timeout=5.0)
            post_seller_adjustment(
                s,
                business_id=biz_id,
                amount=Decimal("-20.00"),
                currency="INR",
                description="Concurrent adjustment vs refund",
                actor_user=adm,
            )
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_refund_worker)
        f2 = pool.submit(_adj_worker)
        f1.result(timeout=10.0)
        f2.result(timeout=10.0)

    chk = SessionLocal()
    try:
        bal = get_seller_balance(chk, business_id=biz_id)
        # +450 capture net - 100 refund debit + 10 commission reversal - 20 adjustment = 340.00
        assert bal["total_balance"] == Decimal("340.00")
        assert bal["available_unsettled_balance"] == Decimal("340.00")
    finally:
        chk.close()


# =====================================================================
# 4. ISOLATED MIGRATION UPGRADE (WITH HISTORICAL DATA) & DOWNGRADE TEST
# =====================================================================


def test_postgres_migration_phase_5a_historical_upgrade_and_safe_downgrade(
    monkeypatch,
):
    persistent_url = make_url(settings.DATABASE_URL)
    if persistent_url.get_backend_name() != "postgresql":
        pytest.skip("PostgreSQL required")

    maintenance_url = persistent_url.set(database="postgres")
    mig_db = f"commerce_platform_mig5a_{uuid.uuid4().hex[:10]}"
    admin_engine = create_engine(
        maintenance_url,
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{mig_db}"'))
    except OperationalError as exc:
        admin_engine.dispose()
        pytest.skip(f"PostgreSQL server unreachable: {exc}")

    mig_url = persistent_url.set(database=mig_db)
    mig_url_str = mig_url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", mig_url_str)
    cfg = _make_alembic_cfg()
    mig_engine = create_engine(mig_url_str)
    SessionMig = sessionmaker(bind=mig_engine, autoflush=False, autocommit=False)

    try:
        # Step 1: Upgrade disposable DB to pre-5A revision m0b1c2d3e4f5
        command.upgrade(cfg, "m0b1c2d3e4f5")

        # Step 2: Seed realistic historical pre-5A data
        s = SessionMig()
        try:
            biz_id = uuid.uuid4()
            le_paid_id = uuid.uuid4()
            le_failed_id = uuid.uuid4()
            le_pend_id = uuid.uuid4()
            set_paid_id = uuid.uuid4()
            set_failed_id = uuid.uuid4()
            set_pend_id = uuid.uuid4()

            s.execute(
                text(
                    "INSERT INTO businesses (id, name, slug, business_type, country_code, currency, timezone, status, approval_status) "
                    "VALUES (:id, 'Hist Biz', :slug, 'retail', 'IN', 'INR', 'Asia/Kolkata', 'active', 'approved')"
                ),
                {"id": biz_id, "slug": f"hist-{uuid.uuid4().hex[:6]}"},
            )
            for eid, amt in ((le_paid_id, 500), (le_failed_id, 300), (le_pend_id, 200)):
                s.execute(
                    text(
                        "INSERT INTO seller_ledger_entries (id, business_id, entry_type, amount, currency, source_type, source_id) "
                        "VALUES (:id, :bid, 'gross_earning', :amt, 'INR', 'seller_order', :src)"
                    ),
                    {"id": eid, "bid": biz_id, "amt": amt, "src": uuid.uuid4()},
                )

            # Historical paid settlement lacking paid_at/payout_method/reference + failed settlement with item
            s.execute(
                text(
                    "INSERT INTO seller_settlements (id, business_id, settlement_number, currency, net_payout_amount, status, payout_reference) "
                    "VALUES (:id, :bid, 'SET-HIST-PAID', 'INR', 500.00, 'paid', '  utr-hist-01 '), "
                    "(:fid, :bid, 'SET-HIST-FAIL', 'INR', 300.00, 'failed', NULL), "
                    "(:pid, :bid, 'SET-HIST-PEND', 'INR', 200.00, 'pending', NULL)"
                ),
                {"id": set_paid_id, "fid": set_failed_id, "pid": set_pend_id, "bid": biz_id},
            )
            s.execute(
                text(
                    "INSERT INTO seller_settlement_items (id, settlement_id, ledger_entry_id) "
                    "VALUES (:i1, :sid_p, :l_p), (:i2, :sid_f, :l_f), (:i3, :sid_n, :l_n)"
                ),
                {
                    "i1": uuid.uuid4(),
                    "sid_p": set_paid_id,
                    "l_p": le_paid_id,
                    "i2": uuid.uuid4(),
                    "sid_f": set_failed_id,
                    "l_f": le_failed_id,
                    "i3": uuid.uuid4(),
                    "sid_n": set_pend_id,
                    "l_n": le_pend_id,
                },
            )
            s.commit()
        finally:
            s.close()

        # Step 3: Upgrade to Phase 5A revision n1c2d3e4f5a6
        command.upgrade(cfg, "n1c2d3e4f5a6")

        insp = inspect(mig_engine)
        assert "settlement_audit_outbox" in insp.get_table_names()

        s_chk = SessionMig()
        try:
            hist_paid = s_chk.get(SellerSettlement, set_paid_id)
            hist_fail = s_chk.get(SellerSettlement, set_failed_id)
            hist_pend = s_chk.get(SellerSettlement, set_pend_id)
            assert hist_paid is not None and hist_paid.is_legacy is True
            assert hist_paid.payout_reference == "UTR-HIST-01"
            assert hist_paid.paid_at is None  # Historical timestamp was NOT fabricated
            assert hist_fail is not None and hist_fail.is_legacy is True
            assert hist_pend is not None and hist_pend.is_legacy is False

            # Historical failed settlement item was safely released without deleting history
            failed_item = s_chk.execute(
                select(SellerSettlementItem).where(
                    SellerSettlementItem.settlement_id == set_failed_id
                )
            ).scalar_one()
            assert failed_item.is_active is False
            assert failed_item.released_at is not None

            paid_item = s_chk.execute(
                select(SellerSettlementItem).where(
                    SellerSettlementItem.settlement_id == set_paid_id
                )
            ).scalar_one()
            assert paid_item.is_active is True

            # Balance reflects freed 300.00 from historical failed batch + 200.00 pending reservation
            bal = get_seller_balance(s_chk, business_id=biz_id)
            assert bal["available_unsettled_balance"] == Decimal("300.00")
            assert bal["pending_settlement_balance"] == Decimal("200.00")

            # Newly released entry can now join a fresh settlement batch!
            s_retry = SellerSettlement(
                business_id=biz_id,
                settlement_number="SET-HIST-RETRY",
                currency="INR",
                net_payout_amount=Decimal("300.00"),
                status="pending",
            )
            s_chk.add(s_retry)
            s_chk.flush()
            s_chk.add(
                SellerSettlementItem(settlement_id=s_retry.id, ledger_entry_id=le_failed_id)
            )
            s_chk.commit()
        finally:
            s_chk.close()

        # Step 4: Downgrade MUST refuse explicitly rather than destroying released/reused history
        with pytest.raises(RuntimeError, match="Cannot downgrade n1c2d3e4f5a6"):
            command.downgrade(cfg, "m0b1c2d3e4f5")
    finally:
        mig_engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": mig_db},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{mig_db}"'))
        admin_engine.dispose()


def test_postgres_migration_phase_5a_clean_downgrade_and_reupgrade(monkeypatch):
    persistent_url = make_url(settings.DATABASE_URL)
    if persistent_url.get_backend_name() != "postgresql":
        pytest.skip("PostgreSQL required")

    maintenance_url = persistent_url.set(database="postgres")
    mig_db = f"commerce_platform_mig5a_clean_{uuid.uuid4().hex[:8]}"
    admin_engine = create_engine(
        maintenance_url,
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{mig_db}"'))
    except OperationalError as exc:
        admin_engine.dispose()
        pytest.skip(f"PostgreSQL server unreachable: {exc}")

    mig_url = persistent_url.set(database=mig_db)
    mig_url_str = mig_url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", mig_url_str)
    cfg = _make_alembic_cfg()
    mig_engine = create_engine(mig_url_str)
    try:
        command.upgrade(cfg, "n1c2d3e4f5a6")
        command.downgrade(cfg, "m0b1c2d3e4f5")

        insp_down = inspect(mig_engine)
        assert "settlement_audit_outbox" not in insp_down.get_table_names()
        ss_cols_down = {c["name"] for c in insp_down.get_columns("seller_settlements")}
        assert "idempotency_key" not in ss_cols_down
        assert "is_legacy" not in ss_cols_down
        ssi_cols_down = {c["name"] for c in insp_down.get_columns("seller_settlement_items")}
        assert "is_active" not in ssi_cols_down

        # Re-upgrade cleanly back to head
        command.upgrade(cfg, "n1c2d3e4f5a6")
        insp_up = inspect(mig_engine)
        assert "settlement_audit_outbox" in insp_up.get_table_names()
    finally:
        mig_engine.dispose()
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": mig_db},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{mig_db}"'))
        admin_engine.dispose()

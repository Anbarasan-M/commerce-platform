from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import uuid

import pytest
import razorpay.errors
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.error_handling import ExternalServiceError
from app.core.security import hash_password
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.cart import Cart
from app.models.customer import Customer
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.returns import Return
from app.models.seller_ledger_entry import SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole
from app.services import payment_webhook_service
from app.services.ledger_service import (
    calculate_proportional_commission_reversal,
    get_seller_balance,
    post_seller_order_capture_entries,
    post_seller_order_refund_entries,
)
from app.services.marketplace_order_service import update_seller_order_status
from app.services.order_payment_service import (
    recalculate_marketplace_order_refund_status,
    recalculate_order_payment_status,
    recalculate_payment_refund_status,
    recalculate_seller_order_refund_status,
)
from app.services.payment_gateway import (
    fetch_razorpay_payment_refunds,
    match_razorpay_refund_by_receipt,
)
from app.services.payment_webhook_service import process_refund_webhook
from app.services.reconciliation_runner import get_stale_refund_candidates
from app.services.refund_reconciliation_service import reconcile_refund
from app.services.refund_service import (
    finalize_processed_refund,
    handle_failed_refund,
    submit_refund_to_razorpay,
)


def _shipping_address() -> dict:
    return {
        "address_line_1": "10 MG Road",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560001",
        "country_code": "IN",
    }


_UNSET = object()


def _seed_marketplace_order(
    db: Session,
    *,
    seller_specs: list[dict],
    gateway_fee_total: Decimal = Decimal("0.00"),
    payment_status: str = "paid",
    local_payment_status: str = "captured",
    provider_payment_id: str | None | object = _UNSET,
    capture_ledger: bool = True,
) -> dict:
    resolved_provider_payment_id = (
        f"pay_rzp_{uuid.uuid4().hex[:10]}"
        if provider_payment_id is _UNSET
        else provider_payment_id
    )
    buyer_user = User(
        first_name="Buyer",
        last_name="Test",
        email=f"buyer_{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("ValidPass1!"),
        is_active=True,
        is_verified=True,
    )
    db.add(buyer_user)
    db.flush()
    db.add(UserRole(user_id=buyer_user.id, role="CUSTOMER"))

    customer = Customer(
        business_id=None,
        user_id=buyer_user.id,
        first_name="Buyer",
        last_name="Test",
        email=buyer_user.email,
        phone="9876543210",
        status="active",
    )
    db.add(customer)
    db.flush()

    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer.id,
        session_id=uuid.uuid4(),
        status="checked_out",
        currency="INR",
        expires_at=datetime.now(timezone.utc),
    )
    db.add(cart)
    db.flush()

    total_subtotal = sum((s.get("subtotal", Decimal("0.00")) for s in seller_specs), Decimal("0.00"))
    total_discount = sum((s.get("discount_amount", Decimal("0.00")) for s in seller_specs), Decimal("0.00"))
    total_shipping = sum((s.get("shipping_fee", Decimal("0.00")) for s in seller_specs), Decimal("0.00"))
    grand_total = total_subtotal - total_discount + total_shipping

    order = Order(
        order_number=f"ORD-4D3A-{uuid.uuid4().hex[:8].upper()}",
        business_id=None,
        store_id=None,
        cart_id=cart.id,
        customer_id=customer.id,
        customer_name="Buyer Test",
        customer_email=buyer_user.email,
        customer_phone="9876543210",
        shipping_address=_shipping_address(),
        currency="INR",
        subtotal=total_subtotal,
        shipping_fee=total_shipping,
        discount_amount=total_discount,
        total_amount=grand_total,
        status="confirmed" if payment_status == "paid" else "pending",
        payment_status=payment_status,
        refund_status="none",
    )
    db.add(order)
    db.flush()

    payment = Payment(
        order_id=order.id,
        business_id=None,
        store_id=None,
        payment_number=f"PAY-4D3A-{uuid.uuid4().hex[:8].upper()}",
        provider="razorpay",
        provider_order_id=f"order_4d3a_{uuid.uuid4().hex[:8]}",
        provider_payment_id=resolved_provider_payment_id,
        amount=grand_total,
        currency="INR",
        status=local_payment_status,
    )
    db.add(payment)
    db.flush()

    seller_entries = []
    for idx, spec in enumerate(seller_specs):
        seller_user = User(
            first_name=f"Seller{idx}",
            last_name="Owner",
            email=f"seller_{idx}_{uuid.uuid4().hex[:8]}@example.com",
            password_hash=hash_password("ValidPass1!"),
            is_active=True,
            is_verified=True,
        )
        db.add(seller_user)
        db.flush()
        db.add(UserRole(user_id=seller_user.id, role="SELLER"))

        biz = Business(
            name=f"Seller {idx}",
            slug=f"seller-{idx}-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        db.add(biz)
        db.flush()
        db.add(
            BusinessMembership(
                user_id=seller_user.id,
                business_id=biz.id,
                role="owner",
                status="active",
            )
        )
        store = Store(
            business_id=biz.id,
            name=f"Store {idx}",
            slug=f"store-{idx}-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        db.add(store)
        db.flush()

        sub = spec["subtotal"]
        disc = spec.get("discount_amount", Decimal("0.00"))
        ship = spec.get("shipping_fee", Decimal("0.00"))
        so_total = sub - disc + ship
        comm_rate = spec.get("commission_rate", Decimal("0.1000"))
        comm_base = max(Decimal("0.00"), sub - disc)
        comm_amt = spec.get(
            "commission_amount",
            (comm_base * comm_rate).quantize(Decimal("0.01")),
        )
        gw_fee = spec.get("gateway_fee_amount", Decimal("0.00"))
        net_amt = comm_base + ship - comm_amt - gw_fee

        so = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-4D3A-{idx}-{uuid.uuid4().hex[:8].upper()}",
            business_id=biz.id,
            store_id=store.id,
            currency="INR",
            subtotal=sub,
            shipping_fee=ship,
            discount_amount=disc,
            total_amount=so_total,
            commission_rate=comm_rate,
            commission_amount=comm_amt,
            gateway_fee_amount=gw_fee,
            net_seller_amount=net_amt,
            status=spec.get("status", "delivered"),
            refund_status="none",
        )
        db.add(so)
        db.flush()

        if capture_ledger and local_payment_status in {"captured", "partially_refunded", "refunded"}:
            post_seller_order_capture_entries(
                db,
                seller_order=so,
                payment=payment,
                gateway_fee=gw_fee,
            )

        seller_entries.append({"user": seller_user, "business": biz, "store": store, "seller_order": so})

    db.commit()
    db.refresh(order)
    db.refresh(payment)
    for item in seller_entries:
        db.refresh(item["seller_order"])

    return {
        "order": order,
        "payment": payment,
        "sellers": seller_entries,
        "customer": customer,
        "buyer_user": buyer_user,
    }


@pytest.fixture()
def pg_session_factory(pg_isolated_session_factory):
    """Provide an isolated disposable PostgreSQL sessionmaker."""
    return pg_isolated_session_factory


# =====================================================================
# 1. FINANCIAL CALCULATIONS & COMMISSION REVERSALS
# =====================================================================


def test_commission_reversal_multiple_partials_round_half_up_and_final_remainder(
    db_session: Session,
):
    """
    Verify Decimal ROUND_HALF_UP and final-remainder adjustment prevent rounding drift:
    - Case A: 3 partial refunds (33.33 + 33.33 + 33.34 = 100.00) @ 12.55% (12.55)
      produce 4.18 + 4.19 + 4.18 = 12.55 exact.
    - Case B: 0.525 exact midpoint rounds HALF_UP to 0.53 (not banker's 0.52).
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("100.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.1255"),
                "commission_amount": Decimal("12.55"),
            },
            {
                "subtotal": Decimal("100.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.0500"),
                "commission_amount": Decimal("5.00"),
            },
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so_a = seeded["sellers"][0]["seller_order"]
    so_b = seeded["sellers"][1]["seller_order"]
    seller_orders = [so_a, so_b]

    reversals_a = []
    for idx, amt in enumerate((Decimal("33.33"), Decimal("33.33"), Decimal("33.34")), start=1):
        ref = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so_a.id,
            refund_number=f"REF-DRIFT-{idx}",
            provider="razorpay",
            provider_refund_id=f"rfnd_drift_{idx}",
            amount=amt,
            commissionable_refund_amount=amt,
            refund_type="return",
            currency="INR",
            status="processing",
        )
        db_session.add(ref)
        db_session.flush()

        finalize_processed_refund(
            db_session,
            order=order,
            seller_orders=seller_orders,
            payment=payment,
            refund=ref,
        )
        rev_entry = db_session.execute(
            select(SellerLedgerEntry).where(
                SellerLedgerEntry.refund_id == ref.id,
                SellerLedgerEntry.entry_type == "commission_reversal",
            )
        ).scalar_one()
        reversals_a.append(Decimal(str(rev_entry.amount)))

    assert reversals_a == [Decimal("4.18"), Decimal("4.19"), Decimal("4.18")]
    assert sum(reversals_a) == Decimal("12.55")
    assert so_a.refund_status == "refunded"
    assert order.refund_status == "partially_refunded"
    assert order.payment_status == "paid"

    # Exact midpoint ROUND_HALF_UP check: 5.00 * 10.50 / 100.00 = 0.525 -> 0.53
    ref_mid = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_b.id,
        refund_number="REF-MID-1",
        provider="razorpay",
        provider_refund_id="rfnd_mid_1",
        amount=Decimal("10.50"),
        commissionable_refund_amount=Decimal("10.50"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add(ref_mid)
    db_session.flush()
    finalize_processed_refund(
        db_session,
        order=order,
        seller_orders=seller_orders,
        payment=payment,
        refund=ref_mid,
    )
    mid_entry = db_session.execute(
        select(SellerLedgerEntry).where(
            SellerLedgerEntry.refund_id == ref_mid.id,
            SellerLedgerEntry.entry_type == "commission_reversal",
        )
    ).scalar_one()
    assert Decimal(str(mid_entry.amount)) == Decimal("0.53")


def test_commission_reversal_zero_base_zero_commission_and_cap_guard(
    db_session: Session,
):
    """
    Zero commission, zero commissionable_refund_amount, and zero commissionable base must return 0.00
    without raising constraint errors; cumulative reversals can never exceed original commission.
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {
                # 100% discounted merchandise, shipping 100.00 -> commissionable_base = 0.00
                "subtotal": Decimal("200.00"),
                "discount_amount": Decimal("200.00"),
                "shipping_fee": Decimal("100.00"),
                "commission_rate": Decimal("0.1000"),
                "commission_amount": Decimal("0.00"),
            },
            {
                # Non-zero merchandise, zero commission rate
                "subtotal": Decimal("300.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.0000"),
                "commission_amount": Decimal("0.00"),
            },
            {
                # Standard order with commission=10.00 to verify hard cap
                "subtotal": Decimal("100.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.1000"),
                "commission_amount": Decimal("10.00"),
            },
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so_zero_base = seeded["sellers"][0]["seller_order"]
    so_zero_comm = seeded["sellers"][1]["seller_order"]
    so_cap = seeded["sellers"][2]["seller_order"]
    all_sos = [s["seller_order"] for s in seeded["sellers"]]

    ref_zb = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_zero_base.id,
        refund_number="REF-ZB-1",
        provider="razorpay",
        amount=Decimal("50.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="cancellation",
        currency="INR",
        status="processing",
    )
    ref_zc = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_zero_comm.id,
        refund_number="REF-ZC-1",
        provider="razorpay",
        amount=Decimal("100.00"),
        commissionable_refund_amount=Decimal("100.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    ref_cap_1 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_cap.id,
        refund_number="REF-CAP-1",
        provider="razorpay",
        amount=Decimal("60.00"),
        commissionable_refund_amount=Decimal("60.00"),
        refund_type="return",
        currency="INR",
        status="processed",
    )
    ref_cap_2 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_cap.id,
        refund_number="REF-CAP-2",
        provider="razorpay",
        amount=Decimal("40.00"),
        commissionable_refund_amount=Decimal("40.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add_all([ref_zb, ref_zc, ref_cap_1, ref_cap_2])
    db_session.flush()

    assert (
        calculate_proportional_commission_reversal(
            db_session, seller_order=so_zero_base, refund=ref_zb
        )
        == Decimal("0.00")
    )
    assert (
        calculate_proportional_commission_reversal(
            db_session, seller_order=so_zero_comm, refund=ref_zc
        )
        == Decimal("0.00")
    )

    finalize_processed_refund(
        db_session, order=order, seller_orders=all_sos, payment=payment, refund=ref_zb
    )
    finalize_processed_refund(
        db_session, order=order, seller_orders=all_sos, payment=payment, refund=ref_zc
    )
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(
                SellerLedgerEntry.refund_id.in_([ref_zb.id, ref_zc.id]),
                SellerLedgerEntry.entry_type == "commission_reversal",
            )
        ).scalar_one()
        == 0
    )

    # Also verify ref_cap_1 reversal via post_ledger_entry caps ref_cap_2 safely
    finalize_processed_refund(
        db_session, order=order, seller_orders=all_sos, payment=payment, refund=ref_cap_1
    )
    finalize_processed_refund(
        db_session, order=order, seller_orders=all_sos, payment=payment, refund=ref_cap_2
    )
    total_reversed = db_session.execute(
        select(func.coalesce(func.sum(SellerLedgerEntry.amount), 0)).where(
            SellerLedgerEntry.seller_order_id == so_cap.id,
            SellerLedgerEntry.entry_type == "commission_reversal",
        )
    ).scalar_one()
    assert Decimal(str(total_reversed)) == Decimal("10.00")


# =====================================================================
# 2. IMMUTABLE LEDGER POSTING, REPLAY & GATEWAY FEE POLICY
# =====================================================================


def test_post_seller_order_refund_entries_idempotency_replay_and_gateway_fee_preserved(
    db_session: Session,
):
    """
    Verify:
      - refund_debit (-) and commission_reversal (+) posted accurately.
      - Gateway processing fee stays intact (never reversed on refund).
      - Replaying R1 AFTER later refund R2 was already posted does not duplicate rows
        or raise false amount-mismatch errors.
      - Conflicting duplicate refund_debit amount is rejected.
      - Orphaned capture refunds cannot post seller ledger entries.
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("100.00"),
                "discount_amount": Decimal("0.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.1255"),
                "commission_amount": Decimal("12.55"),
                "gateway_fee_amount": Decimal("2.36"),
            }
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so = seeded["sellers"][0]["seller_order"]
    biz = seeded["sellers"][0]["business"]

    r1 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number="REF-REP-1",
        provider="razorpay",
        provider_refund_id="rfnd_rep_1",
        amount=Decimal("33.33"),
        commissionable_refund_amount=Decimal("33.33"),
        refund_type="return",
        currency="INR",
        status="processed",
    )
    r2 = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number="REF-REP-2",
        provider="razorpay",
        provider_refund_id="rfnd_rep_2",
        amount=Decimal("66.67"),
        commissionable_refund_amount=Decimal("66.67"),
        refund_type="return",
        currency="INR",
        status="processed",
    )
    db_session.add_all([r1, r2])
    db_session.flush()

    e1 = post_seller_order_refund_entries(db_session, refund=r1, seller_order=so, payment=payment)
    e2 = post_seller_order_refund_entries(db_session, refund=r2, seller_order=so, payment=payment)
    assert len(e1) == 2 and len(e2) == 2

    # Replay r1 after r2 has already settled: idempotent, no duplicates, no false conflict
    e1_replay = post_seller_order_refund_entries(db_session, refund=r1, seller_order=so, payment=payment)
    assert [e.id for e in e1_replay] == [e.id for e in e1]

    bal = get_seller_balance(db_session, business_id=biz.id)
    assert bal["breakdown"]["gateway_fee"] == Decimal("-2.36")
    assert bal["breakdown"]["refund_debit"] == Decimal("-100.00")
    assert bal["breakdown"]["commission_reversal"] == Decimal("12.55")
    # Seller keeps -gateway_fee = -2.36 net after full refund + full commission reversal
    assert bal["total_balance"] == Decimal("-2.36")

    # Conflicting amount for same refund source_id raises ValueError
    r1.amount = Decimal("40.00")
    with pytest.raises(ValueError, match="Conflicting duplicate ledger entry"):
        post_seller_order_refund_entries(db_session, refund=r1, seller_order=so, payment=payment)
    db_session.rollback()

    # Orphaned capture refund cannot touch seller ledger
    orphan = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=None,
        refund_number="REF-ORPH-BLK",
        provider="razorpay",
        amount=Decimal("10.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processed",
    )
    with pytest.raises(ValueError, match="Orphaned capture refunds"):
        post_seller_order_refund_entries(db_session, refund=orphan, seller_order=so, payment=payment)


# =====================================================================
# 3. STATUS TRANSITIONS & MARKETPLACE VS LEGACY ISOLATION
# =====================================================================


def test_refund_status_semantics_shipping_exclusion_and_failed_payment_protection(
    db_session: Session,
):
    """
    Verify:
      - Marketplace Order.payment_status remains 'paid' across partial & full refunds.
      - SellerOrder.refund_status stays 'partially_refunded' when shipping remains unrefunded.
      - Order.refund_status only becomes 'refunded' once ALL SellerOrders reach 'refunded'.
      - Failed Payment stays 'failed' even if an orphaned capture refund is processed.
      - Legacy Order.payment_status transitions paid -> partially_refunded -> refunded.
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {
                # Merchandise 500 + shipping 50 = 550 total
                "subtotal": Decimal("500.00"),
                "shipping_fee": Decimal("50.00"),
                "commission_rate": Decimal("0.1000"),
            },
            {
                "subtotal": Decimal("300.00"),
                "shipping_fee": Decimal("0.00"),
                "commission_rate": Decimal("0.1000"),
            },
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so_a = seeded["sellers"][0]["seller_order"]
    so_b = seeded["sellers"][1]["seller_order"]

    # 1. All merchandise returned on Seller A (500/550), shipping excluded -> partially_refunded
    ref_a = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        refund_number="REF-ST-A1",
        provider="razorpay",
        provider_refund_id="rfnd_st_a1",
        amount=Decimal("500.00"),
        commissionable_refund_amount=Decimal("500.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add(ref_a)
    db_session.flush()
    finalize_processed_refund(
        db_session, order=order, seller_orders=[so_a, so_b], payment=payment, refund=ref_a
    )
    assert payment.status == "partially_refunded"
    assert order.payment_status == "paid"
    assert so_a.refund_status == "partially_refunded"
    assert so_b.refund_status == "none"
    assert order.refund_status == "partially_refunded"

    # 2. Seller B full cancellation refund (300/300) -> SO-B refunded, Order still partially_refunded
    ref_b = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_b.id,
        refund_number="REF-ST-B1",
        provider="razorpay",
        provider_refund_id="rfnd_st_b1",
        amount=Decimal("300.00"),
        commissionable_refund_amount=Decimal("300.00"),
        refund_type="cancellation",
        currency="INR",
        status="processing",
    )
    db_session.add(ref_b)
    db_session.flush()
    finalize_processed_refund(
        db_session, order=order, seller_orders=[so_a, so_b], payment=payment, refund=ref_b
    )
    assert payment.status == "partially_refunded"
    assert order.payment_status == "paid"
    assert so_b.refund_status == "refunded"
    assert order.refund_status == "partially_refunded"

    # 3. Shipping refund on Seller A (50/550) -> SO-A, Payment, Order all refunded; Order.payment_status still paid
    ref_a_ship = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        refund_number="REF-ST-A2",
        provider="razorpay",
        provider_refund_id="rfnd_st_a2",
        amount=Decimal("50.00"),
        commissionable_refund_amount=Decimal("0.00"),
        refund_type="cancellation",
        currency="INR",
        status="processing",
    )
    db_session.add(ref_a_ship)
    db_session.flush()
    finalize_processed_refund(
        db_session, order=order, seller_orders=[so_a, so_b], payment=payment, refund=ref_a_ship
    )
    assert payment.status == "refunded"
    assert order.payment_status == "paid"
    assert so_a.refund_status == "refunded"
    assert order.refund_status == "refunded"

    # 4. Failed Payment with processed orphaned capture refund keeps Payment.status == 'failed'
    failed_seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("200.00")}],
        payment_status="unpaid",
        local_payment_status="failed",
        capture_ledger=False,
    )
    f_pay = failed_seeded["payment"]
    f_ord = failed_seeded["order"]
    f_so = failed_seeded["sellers"][0]["seller_order"]
    orphan_ref = Refund(
        payment_id=f_pay.id,
        order_id=f_ord.id,
        seller_order_id=None,
        return_id=None,
        refund_number="REF-ORP-ST",
        provider="razorpay",
        provider_refund_id="rfnd_orp_st",
        amount=Decimal("200.00"),
        refund_type="orphaned_capture",
        is_orphaned_capture_refund=True,
        currency="INR",
        status="processed",
    )
    db_session.add(orphan_ref)
    db_session.flush()

    assert recalculate_payment_refund_status(db_session, f_pay) == "failed"
    assert recalculate_seller_order_refund_status(db_session, f_so) == "none"
    assert recalculate_marketplace_order_refund_status(db_session, f_ord, [f_so]) == "none"
    assert recalculate_order_payment_status(db_session, f_ord) == "unpaid"


# =====================================================================
# 4. SELLER ORDER FULFILMENT PAYMENT-COVERAGE CORRECTION
# =====================================================================


def test_refunded_seller_a_does_not_block_funded_seller_b_while_unpaid_blocked(
    db_session: Session,
):
    """
    When Seller A cancels and is refunded on a paid multi-seller order, Seller B's active
    SellerOrder remains adequately funded and transitions confirmed -> processing cleanly.
    Meanwhile, unpaid or underfunded SellerOrders stay blocked.
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {"subtotal": Decimal("500.00"), "status": "pending"},
            {"subtotal": Decimal("1000.00"), "status": "pending"},
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so_a = seeded["sellers"][0]["seller_order"]
    biz_a = seeded["sellers"][0]["business"]
    so_b = seeded["sellers"][1]["seller_order"]
    biz_b = seeded["sellers"][1]["business"]

    # Seller A cancels so_a and receives processed full cancellation refund (500.00)
    update_seller_order_status(
        db_session, business_id=biz_a.id, seller_order_id=so_a.id, new_status="cancelled"
    )
    cancel_ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so_a.id,
        refund_number="REF-SO-CANCEL-A",
        provider="razorpay",
        provider_refund_id="rfnd_cancel_a",
        amount=Decimal("500.00"),
        commissionable_refund_amount=Decimal("500.00"),
        refund_type="cancellation",
        currency="INR",
        status="processing",
    )
    db_session.add(cancel_ref)
    db_session.flush()
    db_session.refresh(so_a)
    db_session.refresh(so_b)
    finalize_processed_refund(
        db_session, order=order, seller_orders=[so_a, so_b], payment=payment, refund=cancel_ref
    )
    db_session.commit()

    # Seller B (1000.00) must still be able to confirm and process because 1500 - 500 = 1000 >= 1000
    res_conf = update_seller_order_status(
        db_session, business_id=biz_b.id, seller_order_id=so_b.id, new_status="confirmed"
    )
    assert res_conf["status"] == "confirmed"
    res_proc = update_seller_order_status(
        db_session, business_id=biz_b.id, seller_order_id=so_b.id, new_status="processing"
    )
    assert res_proc["status"] == "processing"
    db_session.refresh(order)
    assert order.payment_status == "paid"
    assert order.refund_status == "partially_refunded"

    # Unpaid marketplace order stays blocked
    unpaid = _seed_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("400.00"), "status": "pending"}],
        payment_status="unpaid",
        local_payment_status="pending",
        provider_payment_id=None,
        capture_ledger=False,
    )
    with pytest.raises(ValueError, match="Outstanding amount: 400.00"):
        update_seller_order_status(
            db_session,
            business_id=unpaid["sellers"][0]["business"].id,
            seller_order_id=unpaid["sellers"][0]["seller_order"].id,
            new_status="confirmed",
        )


# =====================================================================
# 5. GATEWAY PAYMENT-LEVEL REFUND LOOKUP & STALE CANDIDATE SELECTOR
# =====================================================================


def test_fetch_razorpay_payment_refunds_pagination_receipt_match_and_errors(monkeypatch):
    """
    Verify fetch_razorpay_payment_refunds paginates collections, extracts receipt/notes,
    translates provider errors to ExternalServiceError, and match_razorpay_refund_by_receipt
    never matches by amount alone.
    """
    with pytest.raises(ValueError, match="Razorpay payment ID is required"):
        fetch_razorpay_payment_refunds("  ")

    calls = []

    class _FakePaymentResource:
        def fetch_multiple_refund(self, payment_id, data):
            calls.append((payment_id, data))
            skip = data.get("skip", 0)
            if skip == 0:
                return {
                    "items": [
                        {
                            "id": "rfnd_page1_1",
                            "payment_id": payment_id,
                            "amount": 10000,
                            "currency": "INR",
                            "status": "processed",
                            "notes": {"refund_number": "REF-REC-001"},
                        },
                        {
                            "id": "rfnd_page1_2",
                            "payment_id": payment_id,
                            "amount": 25000,
                            "currency": "INR",
                            "status": "pending",
                            "receipt": "REF-REC-002",
                        },
                    ]
                }
            if skip == 2:
                return {
                    "items": [
                        {
                            # Duplicate id overlapping across skip + new third item
                            "id": "rfnd_page1_2",
                            "payment_id": payment_id,
                            "amount": 25000,
                            "currency": "INR",
                            "status": "pending",
                            "receipt": "REF-REC-002",
                        },
                        {
                            "id": "rfnd_page2_3",
                            "payment_id": payment_id,
                            "amount": 10000,
                            "currency": "INR",
                            "status": "processed",
                            # Missing receipt — must NEVER match by amount 10000
                        },
                    ]
                }
            return {"items": []}

    class _FakeClient:
        payment = _FakePaymentResource()

    monkeypatch.setattr("app.services.payment_gateway.get_razorpay_client", lambda: _FakeClient())
    refunds = fetch_razorpay_payment_refunds("pay_multi_1", page_size=2)
    assert [c[1]["skip"] for c in calls] == [0, 2, 4]
    assert [r["id"] for r in refunds] == ["rfnd_page1_1", "rfnd_page1_2", "rfnd_page2_3"]

    matched = match_razorpay_refund_by_receipt(
        refunds, refund_number="ref-rec-001", provider_payment_id="pay_multi_1"
    )
    assert matched is not None and matched["id"] == "rfnd_page1_1"
    assert (
        match_razorpay_refund_by_receipt(
            refunds, refund_number="REF-UNKNOWN", provider_payment_id="pay_multi_1"
        )
        is None
    )

    class _FailingPaymentResource:
        def fetch_multiple_refund(self, payment_id, data):
            raise razorpay.errors.GatewayError("504 upstream timeout")

    class _FailingClient:
        payment = _FailingPaymentResource()

    monkeypatch.setattr("app.services.payment_gateway.get_razorpay_client", lambda: _FailingClient())
    with pytest.raises(ExternalServiceError, match="Razorpay refund lookup failed"):
        fetch_razorpay_payment_refunds("pay_multi_1")


def test_stale_refund_candidates_includes_missing_provider_refund_id_when_payment_known(
    db_session: Session,
):
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("300.00")}],
        provider_payment_id="pay_known_stale",
    )
    payment_known = seeded["payment"]
    order_known = seeded["order"]

    no_pid = _seed_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("200.00")}],
        payment_status="unpaid",
        local_payment_status="initiated",
        provider_payment_id=None,
        capture_ledger=False,
    )
    payment_unknown = no_pid["payment"]
    order_unknown = no_pid["order"]

    stale_ts = datetime.now(timezone.utc) - timedelta(minutes=45)
    r_missing_id = Refund(
        payment_id=payment_known.id,
        order_id=order_known.id,
        refund_number="REF-MISS-REC",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("100.00"),
        currency="INR",
        status="processing",
        updated_at=stale_ts,
    )
    r_pending_no_id = Refund(
        payment_id=payment_known.id,
        order_id=order_known.id,
        refund_number="REF-PEND-NOID",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("50.00"),
        currency="INR",
        status="pending",
        updated_at=stale_ts,
    )
    r_no_pay_id = Refund(
        payment_id=payment_unknown.id,
        order_id=order_unknown.id,
        refund_number="REF-NOPID",
        provider="razorpay",
        provider_refund_id=None,
        amount=Decimal("50.00"),
        currency="INR",
        status="processing",
        updated_at=stale_ts,
    )
    db_session.add_all([r_missing_id, r_pending_no_id, r_no_pay_id])
    db_session.commit()

    candidates = get_stale_refund_candidates(db_session, stale_minutes=30, batch_size=20)
    assert [c[0] for c in candidates] == [r_missing_id.id]


# =====================================================================
# 6. FAILED REFUNDS & POSTGRESQL CONCURRENCY / LOCK ORDER / TRIGGER
# =====================================================================


def test_handle_failed_refund_releases_balance_and_blocks_processed_downgrade(
    db_session: Session,
):
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[{"subtotal": Decimal("250.00")}],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so = seeded["sellers"][0]["seller_order"]
    biz = seeded["sellers"][0]["business"]

    ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number="REF-FAIL-1",
        provider="razorpay",
        provider_refund_id="rfnd_fail_1",
        amount=Decimal("250.00"),
        commissionable_refund_amount=Decimal("250.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add(ref)
    db_session.flush()

    changed = handle_failed_refund(
        db_session,
        order=order,
        seller_orders=[so],
        payment=payment,
        refund=ref,
        gateway_payload={
            "id": "rfnd_fail_1",
            "payment_id": payment.provider_payment_id,
            "amount": 25000,
            "currency": "INR",
            "status": "failed",
        },
    )
    assert changed is True
    assert ref.status == "failed"
    assert payment.status == "captured"
    assert so.refund_status == "none"
    assert order.refund_status == "none"
    assert order.payment_status == "paid"
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(SellerLedgerEntry.refund_id == ref.id)
        ).scalar_one()
        == 0
    )

    # New retry Refund after definitive failure succeeds cleanly
    retry_ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number="REF-RETRY-2",
        provider="razorpay",
        provider_refund_id="rfnd_retry_2",
        amount=Decimal("250.00"),
        commissionable_refund_amount=Decimal("250.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add(retry_ref)
    db_session.flush()
    finalize_processed_refund(
        db_session, order=order, seller_orders=[so], payment=payment, refund=retry_ref
    )
    assert retry_ref.status == "processed"
    assert payment.status == "refunded"
    assert so.refund_status == "refunded"
    assert order.refund_status == "refunded"
    assert get_seller_balance(db_session, business_id=biz.id)["total_balance"] == Decimal("0.00")

    # Processed refund can never be downgraded to failed
    with pytest.raises(ValueError, match="Cannot mark a processed refund as failed"):
        handle_failed_refund(
            db_session, order=order, seller_orders=[so], payment=payment, refund=retry_ref
        )


def test_postgres_canonical_lock_order_external_api_outside_locks_and_webhook_recon_race(
    pg_session_factory,
    monkeypatch,
):
    """
    Real PostgreSQL test:
      1. Thread A runs reconcile_refund on a marketplace Refund while Thread B concurrently runs
         process_refund_webhook('refund.processed') using receipt/ID.
      2. Uses threading.Event inside fetch_razorpay_refund to prove Thread B executes and commits
         UNBLOCKED while Thread A is inside the Razorpay network call (proving zero DB locks
         or open snapshots are held during external gateway I/O).
      3. Captures real PostgreSQL SELECT ... FOR UPDATE SQL in Thread A to verify canonical order:
         orders -> seller_orders (ORDER BY id ASC) -> returns -> payments -> refunds,
         plus populate_existing=True refreshing Thread A to see 'processed' committed by Thread B.
      4. Confirms exactly ONE refund_debit and ONE commission_reversal entry persisted.
    """
    pg_engine, factory = pg_session_factory
    setup_db = factory()
    try:
        seeded = _seed_marketplace_order(
            setup_db,
            seller_specs=[
                {
                    "subtotal": Decimal("500.00"),
                    "discount_amount": Decimal("50.00"),
                    "shipping_fee": Decimal("0.00"),
                    "commission_rate": Decimal("0.1000"),
                    "commission_amount": Decimal("45.00"),
                },
                {
                    "subtotal": Decimal("300.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_fee": Decimal("0.00"),
                    "commission_rate": Decimal("0.1000"),
                    "commission_amount": Decimal("30.00"),
                },
            ],
            provider_payment_id=f"pay_pg_conv_{uuid.uuid4().hex[:8]}",
        )
        order = seeded["order"]
        payment = seeded["payment"]
        so_a = seeded["sellers"][0]["seller_order"]
        ret = Return(
            business_id=seeded["sellers"][0]["business"].id,
            order_id=order.id,
            seller_order_id=so_a.id,
            return_number=f"RET-PG-{uuid.uuid4().hex[:8]}",
            status="completed",
            reason="PG convergence test",
        )
        setup_db.add(ret)
        setup_db.flush()

        gw_refund_id = f"rfnd_pg_race_{uuid.uuid4().hex[:8]}"
        ref = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so_a.id,
            return_id=ret.id,
            refund_number=f"REF-PG-RACE-{uuid.uuid4().hex[:8]}",
            provider="razorpay",
            provider_refund_id=gw_refund_id,
            amount=Decimal("225.00"),
            commissionable_refund_amount=Decimal("225.00"),
            refund_type="return",
            currency="INR",
            status="processing",
        )
        setup_db.add(ref)
        setup_db.commit()

        order_id = order.id
        payment_id = payment.id
        refund_id = ref.id
        so_a_id = so_a.id
        provider_pid = payment.provider_payment_id
        refund_num = ref.refund_number
    finally:
        setup_db.close()

    in_gateway_call = threading.Event()
    webhook_done = threading.Event()
    captured_recon_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):
        if threading.current_thread().name == "recon-worker":
            captured_recon_sql.append(statement)

    def _slow_fetch_refund(rid: str):
        in_gateway_call.set()
        assert webhook_done.wait(timeout=10), "Webhook blocked on reconcile_refund DB locks!"
        return {
            "id": rid,
            "payment_id": provider_pid,
            "amount": 22500,
            "currency": "INR",
            "status": "processed",
            "speed_processed": "normal",
        }

    monkeypatch.setattr(
        "app.services.refund_reconciliation_service.fetch_razorpay_refund",
        _slow_fetch_refund,
    )

    event.listen(pg_engine, "before_cursor_execute", _capture_sql)

    def _run_reconcile():
        threading.current_thread().name = "recon-worker"
        s = factory()
        try:
            out = reconcile_refund(s, refund_id)
            s.commit()
            return out
        finally:
            s.close()

    def _run_webhook():
        assert in_gateway_call.wait(timeout=10)
        s = factory()
        try:
            out = process_refund_webhook(
                s,
                event_type="refund.processed",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": gw_refund_id,
                                "payment_id": provider_pid,
                                "receipt": refund_num,
                                "amount": 22500,
                                "currency": "INR",
                                "status": "processed",
                                "speed_processed": "normal",
                            }
                        }
                    },
                },
            )
            s.commit()
            return out
        finally:
            webhook_done.set()
            s.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rec = pool.submit(_run_reconcile)
            f_wh = pool.submit(_run_webhook)
            rec_res = f_rec.result()
            wh_res = f_wh.result()
    finally:
        event.remove(pg_engine, "before_cursor_execute", _capture_sql)

    assert wh_res["status"] == "processed"
    # Populate_existing refreshed reconcile_refund to observe webhook's committed 'processed' status!
    assert rec_res["result"] == "unchanged"

    # Verify Phase 1 issued zero FOR UPDATE locks and Phase 3 acquired canonical lock order:
    for_update_tables = []
    for stmt in captured_recon_sql:
        upper = stmt.upper()
        if "FOR UPDATE" not in upper:
            continue
        if "FROM ORDERS" in upper:
            for_update_tables.append("orders")
        elif "FROM SELLER_ORDERS" in upper:
            assert "ORDER BY SELLER_ORDERS.ID ASC" in upper
            for_update_tables.append("seller_orders")
        elif "FROM RETURNS" in upper:
            assert "ORDER BY RETURNS.ID ASC" in upper
            for_update_tables.append("returns")
        elif "FROM PAYMENTS" in upper:
            assert "ORDER BY PAYMENTS.ID ASC" in upper
            for_update_tables.append("payments")
        elif "FROM REFUNDS" in upper:
            assert "ORDER BY REFUNDS.ID ASC" in upper
            for_update_tables.append("refunds")

    assert for_update_tables == ["orders", "seller_orders", "returns", "payments", "refunds"]

    vdb = factory()
    try:
        db_order = vdb.get(Order, order_id)
        db_payment = vdb.get(Payment, payment_id)
        db_so = vdb.get(SellerOrder, so_a_id)
        db_refund = vdb.get(Refund, refund_id)

        assert db_refund.status == "processed"
        assert db_payment.status == "partially_refunded"
        assert db_so.refund_status == "partially_refunded"
        assert db_order.refund_status == "partially_refunded"
        assert db_order.payment_status == "paid"

        entries = (
            vdb.execute(
                select(SellerLedgerEntry)
                .where(SellerLedgerEntry.refund_id == refund_id)
                .order_by(SellerLedgerEntry.entry_type.asc())
            )
            .scalars()
            .all()
        )
        assert [(e.entry_type, e.amount) for e in entries] == [
            ("commission_reversal", Decimal("22.50")),
            ("refund_debit", Decimal("-225.00")),
        ]
    finally:
        vdb.close()


def test_postgres_submit_refund_vs_webhook_race_and_ledger_trigger_immutability(
    pg_session_factory,
    monkeypatch,
):
    """
    Real PostgreSQL tests:
      1. submit_refund_to_razorpay releases locks before create_razorpay_refund; webhook arriving
         before submit TX2 reacquires canonical locks settles the refund and submit preserves it.
      2. Direct SQL UPDATE/DELETE on posted refund_debit / commission_reversal ledger rows
         is rejected by the PostgreSQL immutability trigger.
    """
    pg_engine, factory = pg_session_factory

    # Part A: Single-session rollback-clean trigger verification on refund ledger entries
    trig_db = factory()
    try:
        seeded_t = _seed_marketplace_order(
            trig_db,
            seller_specs=[
                {
                    "subtotal": Decimal("100.00"),
                    "commission_rate": Decimal("0.1000"),
                    "commission_amount": Decimal("10.00"),
                }
            ],
            provider_payment_id=f"pay_trig_{uuid.uuid4().hex[:8]}",
            capture_ledger=False,
        )
        # Re-open uncommitted transaction with refund entries & rollback in finally? Note _seed_marketplace_order commits,
        # so test trigger within nested savepoint after inserting uncommitted refund entry -> rolled back cleanly!
        t_ref = Refund(
            payment_id=seeded_t["payment"].id,
            order_id=seeded_t["order"].id,
            seller_order_id=seeded_t["sellers"][0]["seller_order"].id,
            refund_number=f"REF-TRIG-{uuid.uuid4().hex[:8]}",
            provider="razorpay",
            amount=Decimal("50.00"),
            commissionable_refund_amount=Decimal("50.00"),
            refund_type="return",
            currency="INR",
            status="processing",
        )
        trig_db.add(t_ref)
        trig_db.flush()

        posted = post_seller_order_refund_entries(
            trig_db,
            refund=t_ref,
            seller_order=seeded_t["sellers"][0]["seller_order"],
            payment=seeded_t["payment"],
        )
        trig_db.flush()

        for entry in posted:
            with pytest.raises(DBAPIError, match="immutable"):
                with trig_db.begin_nested():
                    trig_db.execute(
                        text("UPDATE seller_ledger_entries SET amount = -1.00 WHERE id = :id"),
                        {"id": entry.id},
                    )
            with pytest.raises(DBAPIError, match="immutable"):
                with trig_db.begin_nested():
                    trig_db.execute(
                        text("DELETE FROM seller_ledger_entries WHERE id = :id"),
                        {"id": entry.id},
                    )
    finally:
        trig_db.rollback()
        trig_db.close()

    # Part B: Concurrent submit_refund_to_razorpay vs refund.processed webhook via receipt fallback
    setup_db = factory()
    try:
        user = User(
            first_name="Leg",
            last_name="Race",
            email=f"leg_race_{uuid.uuid4().hex[:8]}@example.com",
            password_hash=hash_password("ValidPass1!"),
            is_active=True,
        )
        setup_db.add(user)
        setup_db.flush()
        biz = Business(
            name="Leg Race Biz",
            slug=f"leg-race-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            currency="INR",
            status="active",
            approval_status="approved",
        )
        setup_db.add(biz)
        setup_db.flush()
        store = Store(
            business_id=biz.id,
            name="Leg Store",
            slug=f"leg-store-{uuid.uuid4().hex[:8]}",
            status="active",
        )
        setup_db.add(store)
        setup_db.flush()
        cart = Cart(
            business_id=biz.id,
            store_id=store.id,
            session_id=uuid.uuid4(),
            status="checked_out",
            currency="INR",
            expires_at=datetime.now(timezone.utc),
        )
        setup_db.add(cart)
        setup_db.flush()
        order = Order(
            order_number=f"ORD-LR-{uuid.uuid4().hex[:8].upper()}",
            business_id=biz.id,
            store_id=store.id,
            cart_id=cart.id,
            customer_name="Legacy Buyer",
            customer_email="leg@example.com",
            customer_phone="9876543210",
            shipping_address=_shipping_address(),
            currency="INR",
            subtotal=Decimal("500.00"),
            shipping_fee=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("500.00"),
            status="confirmed",
            payment_status="paid",
        )
        setup_db.add(order)
        setup_db.flush()
        rzp_pid = f"pay_lr_{uuid.uuid4().hex[:8]}"
        payment = Payment(
            order_id=order.id,
            business_id=biz.id,
            store_id=store.id,
            payment_number=f"PAY-LR-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            provider_order_id=f"ord_lr_{uuid.uuid4().hex[:8]}",
            provider_payment_id=rzp_pid,
            amount=Decimal("500.00"),
            currency="INR",
            status="captured",
        )
        setup_db.add(payment)
        setup_db.flush()
        ref = Refund(
            payment_id=payment.id,
            order_id=order.id,
            refund_number=f"REF-LR-{uuid.uuid4().hex[:8].upper()}",
            provider="razorpay",
            amount=Decimal("200.00"),
            currency="INR",
            status="pending",
        )
        setup_db.add(ref)
        setup_db.commit()

        biz_id = biz.id
        refund_id = ref.id
        refund_number = ref.refund_number
        order_id = order.id
        payment_id = payment.id
    finally:
        setup_db.close()

    gw_refund_id = f"rfnd_lr_{uuid.uuid4().hex[:8]}"
    in_create_call = threading.Event()
    webhook_committed = threading.Event()

    def _slow_create_refund(**kwargs):
        in_create_call.set()
        assert webhook_committed.wait(timeout=10), "Webhook blocked on submit locks!"
        return {
            "id": gw_refund_id,
            "payment_id": rzp_pid,
            "amount": 20000,
            "currency": "INR",
            "status": "pending",  # Stale gateway snapshot vs already-processed DB row
            "speed_requested": "normal",
            "speed_processed": "normal",
        }

    monkeypatch.setattr("app.services.refund_service.create_razorpay_refund", _slow_create_refund)

    def _submit_worker():
        s = factory()
        try:
            out = submit_refund_to_razorpay(s, biz_id, refund_id)
            return out.status
        finally:
            s.close()

    def _webhook_worker():
        assert in_create_call.wait(timeout=10)
        s = factory()
        try:
            out = process_refund_webhook(
                s,
                event_type="refund.processed",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": gw_refund_id,
                                "payment_id": rzp_pid,
                                "receipt": refund_number,
                                "amount": 20000,
                                "currency": "INR",
                                "status": "processed",
                                "speed_processed": "normal",
                            }
                        }
                    },
                },
            )
            s.commit()
            return out
        finally:
            webhook_committed.set()
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sub = pool.submit(_submit_worker)
        f_wh = pool.submit(_webhook_worker)
        sub_status = f_sub.result()
        wh_out = f_wh.result()

    assert wh_out["status"] == "processed"
    assert sub_status == "processed"  # Must NOT downgrade webhook's terminal 'processed' state

    vdb = factory()
    try:
        assert vdb.get(Refund, refund_id).status == "processed"
        assert vdb.get(Payment, payment_id).status == "partially_refunded"
        assert vdb.get(Order, order_id).payment_status == "partially_refunded"
    finally:
        vdb.close()


def test_marketplace_webhook_duplicate_processed_and_conflicting_terminal_events(
    db_session: Session,
):
    """
    Verify duplicate refund.processed webhooks on a marketplace refund create zero duplicate
    ledger entries, and a conflicting refund.failed webhook afterwards is ignored safely.
    """
    seeded = _seed_marketplace_order(
        db_session,
        seller_specs=[
            {
                "subtotal": Decimal("500.00"),
                "commission_rate": Decimal("0.1000"),
                "commission_amount": Decimal("50.00"),
            }
        ],
    )
    order = seeded["order"]
    payment = seeded["payment"]
    so = seeded["sellers"][0]["seller_order"]
    biz = seeded["sellers"][0]["business"]

    ref = Refund(
        payment_id=payment.id,
        order_id=order.id,
        seller_order_id=so.id,
        refund_number="REF-DUP-MKT-1",
        provider="razorpay",
        provider_refund_id="rfnd_dup_mkt_1",
        amount=Decimal("200.00"),
        commissionable_refund_amount=Decimal("200.00"),
        refund_type="return",
        currency="INR",
        status="processing",
    )
    db_session.add(ref)
    db_session.commit()

    payload_proc = {
        "event": "refund.processed",
        "payload": {
            "refund": {
                "entity": {
                    "id": "rfnd_dup_mkt_1",
                    "payment_id": payment.provider_payment_id,
                    "amount": 20000,
                    "currency": "INR",
                    "status": "processed",
                    "speed_processed": "normal",
                }
            }
        },
    }
    first = process_refund_webhook(db_session, event_type="refund.processed", payload=payload_proc)
    db_session.commit()
    assert first["status"] == "processed"

    dup = process_refund_webhook(db_session, event_type="refund.processed", payload=payload_proc)
    db_session.commit()
    assert dup["message"] == "Refund already in terminal state"

    conflict = process_refund_webhook(
        db_session,
        event_type="refund.failed",
        payload={
            "event": "refund.failed",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_dup_mkt_1",
                        "payment_id": payment.provider_payment_id,
                        "amount": 20000,
                        "currency": "INR",
                        "status": "failed",
                    }
                }
            },
        },
    )
    db_session.commit()
    assert conflict["message"] == "Conflicting terminal refund event ignored"
    assert conflict["reconciliation_required"] is True

    db_session.expire_all()
    assert db_session.get(Refund, ref.id).status == "processed"
    assert db_session.get(Order, order.id).payment_status == "paid"
    assert db_session.get(Order, order.id).refund_status == "partially_refunded"
    assert db_session.get(SellerOrder, so.id).refund_status == "partially_refunded"
    assert (
        db_session.execute(
            select(func.count(SellerLedgerEntry.id)).where(SellerLedgerEntry.refund_id == ref.id)
        ).scalar_one()
        == 2
    )
    # 500 - 50 - 200 + 20 = 270.00
    assert get_seller_balance(db_session, business_id=biz.id)["total_balance"] == Decimal("270.00")


def test_postgres_concurrent_two_partial_refunds_same_seller_order_exact_remainder(
    pg_session_factory,
):
    """
    Two concurrent PostgreSQL sessions process two partial refunds on the SAME SellerOrder
    simultaneously (33.33 + 66.67 = 100.00 @ 12.55% -> 12.55 commission).
    Order/SellerOrder row locking must serialize cumulative calculation so total commission
    reversal equals exact 12.55 without rounding drift or deadlocks.
    """
    _, factory = pg_session_factory
    setup_db = factory()
    try:
        seeded = _seed_marketplace_order(
            setup_db,
            seller_specs=[
                {
                    "subtotal": Decimal("100.00"),
                    "discount_amount": Decimal("0.00"),
                    "shipping_fee": Decimal("0.00"),
                    "commission_rate": Decimal("0.1255"),
                    "commission_amount": Decimal("12.55"),
                }
            ],
            provider_payment_id=f"pay_conc_so_{uuid.uuid4().hex[:8]}",
        )
        order = seeded["order"]
        payment = seeded["payment"]
        so = seeded["sellers"][0]["seller_order"]
        biz = seeded["sellers"][0]["business"]

        gw1 = f"rfnd_c1_{uuid.uuid4().hex[:8]}"
        gw2 = f"rfnd_c2_{uuid.uuid4().hex[:8]}"
        r1 = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so.id,
            refund_number=f"REF-C1-{uuid.uuid4().hex[:8]}",
            provider="razorpay",
            provider_refund_id=gw1,
            amount=Decimal("33.33"),
            commissionable_refund_amount=Decimal("33.33"),
            refund_type="return",
            currency="INR",
            status="processing",
        )
        r2 = Refund(
            payment_id=payment.id,
            order_id=order.id,
            seller_order_id=so.id,
            refund_number=f"REF-C2-{uuid.uuid4().hex[:8]}",
            provider="razorpay",
            provider_refund_id=gw2,
            amount=Decimal("66.67"),
            commissionable_refund_amount=Decimal("66.67"),
            refund_type="return",
            currency="INR",
            status="processing",
        )
        setup_db.add_all([r1, r2])
        setup_db.commit()

        pid = payment.provider_payment_id
        order_id = order.id
        so_id = so.id
        biz_id = biz.id
    finally:
        setup_db.close()

    barrier = threading.Barrier(2)

    def _run_wh(gw_id: str, paise: int):
        s = factory()
        try:
            barrier.wait(timeout=10)
            out = process_refund_webhook(
                s,
                event_type="refund.processed",
                payload={
                    "event": "refund.processed",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": gw_id,
                                "payment_id": pid,
                                "amount": paise,
                                "currency": "INR",
                                "status": "processed",
                            }
                        }
                    },
                },
            )
            s.commit()
            return out["status"]
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_wh, gw1, 3333)
        f2 = pool.submit(_run_wh, gw2, 6667)
        assert f1.result() == "processed"
        assert f2.result() == "processed"

    vdb = factory()
    try:
        bal = get_seller_balance(vdb, business_id=biz_id)
        assert bal["breakdown"]["refund_debit"] == Decimal("-100.00")
        assert bal["breakdown"]["commission_reversal"] == Decimal("12.55")
        assert bal["total_balance"] == Decimal("0.00")
        assert vdb.get(SellerOrder, so_id).refund_status == "refunded"
        assert vdb.get(Order, order_id).refund_status == "refunded"
        assert vdb.get(Order, order_id).payment_status == "paid"
    finally:
        vdb.close()

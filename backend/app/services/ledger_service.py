from decimal import Decimal, ROUND_HALF_UP
from math import ceil
import uuid
from uuid import UUID

from sqlalchemy import exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_ledger_entry import LEDGER_ENTRY_TYPES, SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlement, SellerSettlementItem
from app.models.user import User
from app.models.user_role import UserRole

MONEY_QUANT = Decimal("0.01")

POSITIVE_ONLY_ENTRY_TYPES = frozenset(
    {"gross_earning", "shipping_earning", "commission_reversal"}
)
NEGATIVE_ONLY_ENTRY_TYPES = frozenset(
    {"marketplace_commission", "gateway_fee", "refund_debit", "settlement_payout"}
)


def _require_decimal(value: Decimal, field_name: str) -> Decimal:
    if (
        isinstance(value, bool)
        or isinstance(value, float)
        or not isinstance(value, Decimal)
    ):
        raise TypeError(f"{field_name} must be a Decimal, never float")
    return value


def _require_marketplace_admin(
    actor_user: User | None,
    *,
    db: Session | None = None,
) -> User:
    if actor_user is None or not bool(getattr(actor_user, "is_active", False)):
        raise PermissionError(
            "Only active MARKETPLACE_ADMIN users can authorize seller ledger adjustments"
        )
    if "MARKETPLACE_ADMIN" not in actor_user.role_names:
        raise PermissionError(
            "Only active MARKETPLACE_ADMIN users can authorize seller ledger adjustments"
        )
    if db is not None:
        db_admin = db.execute(
            select(User.id)
            .join(UserRole, UserRole.user_id == User.id)
            .where(
                User.id == actor_user.id,
                User.is_active.is_(True),
                UserRole.role == "MARKETPLACE_ADMIN",
            )
            .limit(1)
        ).scalar_one_or_none()
        if db_admin is None:
            raise PermissionError(
                "Only active MARKETPLACE_ADMIN users can authorize seller ledger adjustments"
            )
    return actor_user


def _validate_entry_sign(entry_type: str, amount: Decimal) -> None:
    if entry_type not in LEDGER_ENTRY_TYPES:
        raise ValueError(f"Unsupported ledger entry_type: {entry_type}")
    if amount == Decimal("0.00"):
        raise ValueError("Ledger entry amount cannot be zero")
    if entry_type in POSITIVE_ONLY_ENTRY_TYPES and amount <= Decimal("0.00"):
        raise ValueError(f"{entry_type} ledger entry must be positive")
    if entry_type in NEGATIVE_ONLY_ENTRY_TYPES and amount >= Decimal("0.00"):
        raise ValueError(f"{entry_type} ledger entry must be negative")


def post_ledger_entry(
    db: Session,
    *,
    business_id: UUID,
    entry_type: str,
    amount: Decimal,
    currency: str,
    source_type: str,
    source_id: UUID,
    seller_order_id: UUID | None = None,
    payment_id: UUID | None = None,
    refund_id: UUID | None = None,
    description: str | None = None,
    created_by_user_id: UUID | None = None,
) -> tuple[SellerLedgerEntry, bool]:
    """
    Append an immutable ledger entry within the caller's transaction.

    Uses ON CONFLICT DO NOTHING on (business_id, source_type, source_id, entry_type)
    so concurrent duplicate postings cannot create duplicate entries or abort the transaction.

    Returns (entry, created_bool). Does not commit or rollback.
    """
    quant_amount = _require_decimal(amount, "amount").quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    _validate_entry_sign(entry_type, quant_amount)

    norm_source_type = (source_type or "").strip()
    if not norm_source_type:
        raise ValueError("source_type is required")
    if source_id is None:
        raise ValueError("source_id is required")

    norm_currency = (currency or "").strip().upper()
    if len(norm_currency) != 3:
        raise ValueError("currency must be a 3-letter ISO code")

    business = db.get(Business, business_id)
    if business is None:
        raise ValueError("Seller business not found")
    if business.currency.upper() != norm_currency:
        raise ValueError(
            f"Currency mismatch: seller currency is {business.currency}, got {norm_currency}"
        )

    if seller_order_id is not None:
        so = db.get(SellerOrder, seller_order_id)
        if so is None or so.business_id != business_id:
            raise ValueError("SellerOrder not found for seller business")
        if so.currency.upper() != norm_currency:
            raise ValueError(
                f"Currency mismatch: SellerOrder currency is {so.currency}, got {norm_currency}"
            )

    if payment_id is not None:
        payment = db.get(Payment, payment_id)
        if payment is None:
            raise ValueError("Payment not found")
        if payment.currency.upper() != norm_currency:
            raise ValueError(
                f"Currency mismatch: Payment currency is {payment.currency}, got {norm_currency}"
            )

    if refund_id is not None:
        refund = db.get(Refund, refund_id)
        if refund is None:
            raise ValueError("Refund not found")
        if refund.currency.upper() != norm_currency:
            raise ValueError(
                f"Currency mismatch: Refund currency is {refund.currency}, got {norm_currency}"
            )

    dialect = db.get_bind().dialect.name
    insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert
    new_id = uuid.uuid4()

    stmt = (
        insert_fn(SellerLedgerEntry)
        .values(
            id=new_id,
            business_id=business_id,
            seller_order_id=seller_order_id,
            payment_id=payment_id,
            refund_id=refund_id,
            entry_type=entry_type,
            amount=quant_amount,
            currency=norm_currency,
            source_type=norm_source_type,
            source_id=source_id,
            description=description.strip() if description else None,
            created_by_user_id=created_by_user_id,
        )
        .on_conflict_do_nothing(
            index_elements=["business_id", "source_type", "source_id", "entry_type"]
        )
        .returning(SellerLedgerEntry.id)
    )

    inserted_id = db.execute(stmt).scalar_one_or_none()
    if inserted_id is not None:
        entry = db.get(SellerLedgerEntry, inserted_id)
        return entry, True

    existing = db.execute(
        select(SellerLedgerEntry).where(
            SellerLedgerEntry.business_id == business_id,
            SellerLedgerEntry.source_type == norm_source_type,
            SellerLedgerEntry.source_id == source_id,
            SellerLedgerEntry.entry_type == entry_type,
        )
    ).scalar_one()

    if Decimal(str(existing.amount)) != quant_amount or existing.currency.upper() != norm_currency:
        raise ValueError(
            f"Conflicting duplicate ledger entry for ({norm_source_type}, {source_id}, {entry_type})"
        )

    return existing, False


def post_seller_order_capture_entries(
    db: Session,
    *,
    seller_order: SellerOrder,
    payment: Payment,
    gateway_fee: Decimal = Decimal("0.00"),
) -> list[SellerLedgerEntry]:
    """
    Idempotently post capture-time ledger entries for a SellerOrder within the caller's transaction:
      - gross_earning (+): net merchandise subtotal (subtotal - discount_amount)
      - shipping_earning (+): shipping_fee
      - marketplace_commission (-): commission_amount
      - gateway_fee (-): allocated gateway_fee

    Acquires Business row lock (FOR UPDATE) after parent Order/SellerOrder/Payment locks so
    ledger writes serialize cleanly against settlement creation, approval, and payouts.
    """
    gw_fee = _require_decimal(gateway_fee, "gateway_fee").quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if gw_fee < Decimal("0.00"):
        raise ValueError("gateway_fee cannot be negative")

    if seller_order.currency.upper() != payment.currency.upper():
        raise ValueError(
            f"Currency mismatch between SellerOrder ({seller_order.currency}) "
            f"and Payment ({payment.currency})"
        )

    locked_business = (
        db.execute(
            select(Business)
            .where(Business.id == seller_order.business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalar_one_or_none()
    )
    if locked_business is None:
        raise ValueError("Seller business not found")

    merchandise_gross = max(
        Decimal("0.00"),
        Decimal(str(seller_order.subtotal)) - Decimal(str(seller_order.discount_amount)),
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    shipping = Decimal(str(seller_order.shipping_fee)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    commission = Decimal(str(seller_order.commission_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    posted: list[SellerLedgerEntry] = []
    specs: list[tuple[str, Decimal, str]] = []

    if merchandise_gross > Decimal("0.00"):
        specs.append(
            (
                "gross_earning",
                merchandise_gross,
                f"Gross merchandise earnings for {seller_order.seller_order_number}",
            )
        )
    if shipping > Decimal("0.00"):
        specs.append(
            (
                "shipping_earning",
                shipping,
                f"Shipping earnings for {seller_order.seller_order_number}",
            )
        )
    if commission > Decimal("0.00"):
        specs.append(
            (
                "marketplace_commission",
                -commission,
                f"Marketplace commission ({seller_order.commission_rate}) for {seller_order.seller_order_number}",
            )
        )
    if gw_fee > Decimal("0.00"):
        specs.append(
            (
                "gateway_fee",
                -gw_fee,
                f"Allocated payment gateway fee for {seller_order.seller_order_number}",
            )
        )

    for entry_type, amt, desc in specs:
        entry, _ = post_ledger_entry(
            db,
            business_id=seller_order.business_id,
            entry_type=entry_type,
            amount=amt,
            currency=seller_order.currency,
            source_type="seller_order",
            source_id=seller_order.id,
            seller_order_id=seller_order.id,
            payment_id=payment.id,
            description=desc,
        )
        posted.append(entry)

    return posted


def calculate_proportional_commission_reversal(
    db: Session,
    *,
    seller_order: SellerOrder,
    refund: Refund,
) -> Decimal:
    """
    Compute proportional positive commission reversal for a marketplace refund
    using Decimal ROUND_HALF_UP and an exact final-remainder adjustment.

    Caller must hold FOR UPDATE locks on Order -> SellerOrder (id ASC) -> Refund
    so cumulative ledger and refund aggregations are serialized.
    """
    original_commission = Decimal(str(seller_order.commission_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    commissionable_base = max(
        Decimal("0.00"),
        Decimal(str(seller_order.subtotal))
        - Decimal(str(seller_order.discount_amount)),
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    if (
        refund.commissionable_refund_amount is None
        or original_commission <= Decimal("0.00")
        or commissionable_base <= Decimal("0.00")
    ):
        return Decimal("0.00")

    refund_comm_base = _require_decimal(
        Decimal(str(refund.commissionable_refund_amount)),
        "commissionable_refund_amount",
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if refund_comm_base <= Decimal("0.00"):
        return Decimal("0.00")

    already_reversed_raw = db.execute(
        select(func.coalesce(func.sum(SellerLedgerEntry.amount), 0)).where(
            SellerLedgerEntry.seller_order_id == seller_order.id,
            SellerLedgerEntry.entry_type == "commission_reversal",
            or_(
                SellerLedgerEntry.refund_id.is_(None),
                SellerLedgerEntry.refund_id != refund.id,
            ),
        )
    ).scalar_one()
    already_reversed = Decimal(str(already_reversed_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    remaining_commission = max(
        Decimal("0.00"),
        original_commission - already_reversed,
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    if remaining_commission <= Decimal("0.00"):
        return Decimal("0.00")

    settled_debit_exists = exists(
        select(SellerLedgerEntry.id).where(
            SellerLedgerEntry.refund_id == Refund.id,
            SellerLedgerEntry.entry_type == "refund_debit",
        )
    )
    prior_comm_refunded_raw = db.execute(
        select(
            func.coalesce(
                func.sum(func.coalesce(Refund.commissionable_refund_amount, 0)),
                0,
            )
        ).where(
            Refund.seller_order_id == seller_order.id,
            Refund.status == "processed",
            Refund.is_orphaned_capture_refund.is_(False),
            Refund.id != refund.id,
            settled_debit_exists,
        )
    ).scalar_one()
    prior_comm_refunded = Decimal(str(prior_comm_refunded_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    cumulative_comm_refunded = prior_comm_refunded + refund_comm_base
    if cumulative_comm_refunded >= commissionable_base:
        return remaining_commission

    target_cum_reversal = (
        original_commission * cumulative_comm_refunded / commissionable_base
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    incremental = max(
        Decimal("0.00"),
        target_cum_reversal - already_reversed,
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    return min(incremental, remaining_commission).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )


def post_seller_order_refund_entries(
    db: Session,
    *,
    refund: Refund,
    seller_order: SellerOrder,
    payment: Payment,
) -> list[SellerLedgerEntry]:
    """
    Idempotently post processed refund entries for a marketplace SellerOrder:
      - refund_debit (-): exact customer refund amount
      - commission_reversal (+): proportional reversal (when > 0)

    Gateway processing fees are intentionally NOT reversed on refunds.
    Idempotent replay never duplicates entries or raises false remainder-drift errors.
    """
    if refund.is_orphaned_capture_refund:
        raise ValueError("Orphaned capture refunds cannot post seller ledger entries")
    if refund.seller_order_id != seller_order.id:
        raise ValueError("Refund does not belong to the specified SellerOrder")
    if refund.payment_id != payment.id:
        raise ValueError("Refund does not belong to the specified Payment")

    if (
        seller_order.currency.upper() != refund.currency.upper()
        or refund.currency.upper() != payment.currency.upper()
    ):
        raise ValueError(
            f"Currency mismatch between SellerOrder ({seller_order.currency}), "
            f"Payment ({payment.currency}), and Refund ({refund.currency})"
        )

    # Lock owning seller Business strictly after Order -> ... -> Refund locks so
    # refund ledger debits + commission reversals serialize atomically against settlements.
    locked_business = (
        db.execute(
            select(Business)
            .where(Business.id == seller_order.business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalar_one_or_none()
    )
    if locked_business is None:
        raise ValueError("Seller business not found")

    posted: list[SellerLedgerEntry] = []
    # Tax remains outside SellerLedgerEntry (never credited on capture, never debited on refund).
    tax_refund = Decimal(str(getattr(refund, "tax_refund_amount", None) or "0.00")).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if tax_refund < Decimal("0.00"):
        raise ValueError("tax_refund_amount cannot be negative")
    seller_debit_base = max(
        Decimal("0.00"),
        Decimal(str(refund.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP) - tax_refund,
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    if seller_debit_base > Decimal("0.00"):
        debit_amount = -seller_debit_base
        debit_entry, _ = post_ledger_entry(
            db,
            business_id=seller_order.business_id,
            entry_type="refund_debit",
            amount=debit_amount,
            currency=refund.currency,
            source_type="refund",
            source_id=refund.id,
            seller_order_id=seller_order.id,
            payment_id=payment.id,
            refund_id=refund.id,
            description=(
                f"Refund {refund.refund_number} debit for {seller_order.seller_order_number}"
            ),
        )
        posted.append(debit_entry)

    # Preserve existing reversal entry on replay without recalculating against newer refunds.
    existing_reversal = db.execute(
        select(SellerLedgerEntry).where(
            SellerLedgerEntry.business_id == seller_order.business_id,
            SellerLedgerEntry.source_type == "refund",
            SellerLedgerEntry.source_id == refund.id,
            SellerLedgerEntry.entry_type == "commission_reversal",
        )
    ).scalar_one_or_none()
    if existing_reversal is not None:
        if existing_reversal.currency.upper() != refund.currency.upper():
            raise ValueError("Conflicting duplicate commission reversal currency")
        posted.append(existing_reversal)
        return posted

    reversal_amount = calculate_proportional_commission_reversal(
        db,
        seller_order=seller_order,
        refund=refund,
    )
    if reversal_amount > Decimal("0.00"):
        rev_entry, _ = post_ledger_entry(
            db,
            business_id=seller_order.business_id,
            entry_type="commission_reversal",
            amount=reversal_amount,
            currency=refund.currency,
            source_type="refund",
            source_id=refund.id,
            seller_order_id=seller_order.id,
            payment_id=payment.id,
            refund_id=refund.id,
            description=(
                f"Commission reversal for refund {refund.refund_number} "
                f"on {seller_order.seller_order_number}"
            ),
        )
        posted.append(rev_entry)

    return posted


def post_seller_adjustment(
    db: Session,
    *,
    business_id: UUID,
    amount: Decimal,
    currency: str,
    description: str,
    actor_user: User,
    seller_order_id: UUID | None = None,
    reference_id: UUID | None = None,
) -> tuple[SellerLedgerEntry, bool]:
    """
    Post an admin-authorized credit (+) or debit (-) seller_adjustment with audit metadata.

    Acquires Business row lock (FOR UPDATE) before posting so seller adjustments serialize
    strictly in canonical hierarchy order (Business -> SellerLedgerEntry) against settlement
    creation and other seller-level balance mutations. Commits atomically.
    """
    _require_marketplace_admin(actor_user, db=db)
    if not description or not description.strip():
        raise ValueError("Adjustment description is required for audit trail")

    try:
        # Lock Business row first (Business -> SellerLedgerEntry canonical prefix).
        locked_business = db.execute(
            select(Business)
            .where(Business.id == business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if locked_business is None:
            raise ValueError("Seller business not found")

        entry, created = post_ledger_entry(
            db,
            business_id=business_id,
            entry_type="seller_adjustment",
            amount=amount,
            currency=currency,
            source_type="admin_adjustment",
            source_id=reference_id or uuid.uuid4(),
            seller_order_id=seller_order_id,
            description=description,
            created_by_user_id=actor_user.id,
        )
        db.commit()
        db.refresh(entry)
        return entry, created
    except Exception:
        db.rollback()
        raise


def post_compensating_entry(
    db: Session,
    *,
    original_entry_id: UUID,
    reason: str,
    actor_user: User,
    amount: Decimal | None = None,
    reference_id: UUID | None = None,
) -> tuple[SellerLedgerEntry, bool]:
    """
    Post an append-only compensating seller_adjustment referencing an immutable ledger entry.
    Defaults to exact negation (-original.amount) when amount is omitted.

    Resolves the owning Business first via unlocked projection, then acquires row locks
    strictly in canonical order (Business -> SellerLedgerEntry) to avoid lock-order inversion.
    """
    _require_marketplace_admin(actor_user, db=db)
    if not reason or not reason.strip():
        raise ValueError("Compensating entry reason is required")

    target_business_id = db.execute(
        select(SellerLedgerEntry.business_id).where(
            SellerLedgerEntry.id == original_entry_id
        )
    ).scalar_one_or_none()
    if target_business_id is None:
        raise ValueError("Original ledger entry not found")

    try:
        # Canonical lock hierarchy: Business -> SellerLedgerEntry (never reverse order).
        locked_business = db.execute(
            select(Business)
            .where(Business.id == target_business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if locked_business is None:
            raise ValueError("Seller business not found")

        original = db.execute(
            select(SellerLedgerEntry)
            .where(SellerLedgerEntry.id == original_entry_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if original is None:
            raise ValueError("Original ledger entry not found")

        comp_amount = (
            -Decimal(str(original.amount))
            if amount is None
            else _require_decimal(amount, "amount")
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        entry, created = post_ledger_entry(
            db,
            business_id=original.business_id,
            entry_type="seller_adjustment",
            amount=comp_amount,
            currency=original.currency,
            source_type="compensating_entry",
            source_id=reference_id or original.id,
            seller_order_id=original.seller_order_id,
            payment_id=original.payment_id,
            refund_id=original.refund_id,
            description=f"Compensating entry for {original.id}: {reason.strip()}",
            created_by_user_id=actor_user.id,
        )
        db.commit()
        db.refresh(entry)
        return entry, created
    except Exception:
        db.rollback()
        raise


def get_seller_balance(
    db: Session,
    *,
    business_id: UUID,
    currency: str | None = None,
) -> dict:
    """
    Calculate currency-isolated Decimal balances for a seller from immutable ledger entries.

    - total_balance: net sum of all ledger entries (including settlement_payouts)
    - available_unsettled_balance (also returned as unsettled_balance for compatibility):
      net sum of eligible entries not claimed by an active item on a pending/approved/paid
      settlement (failed settlements' inactive/released items remain eligible; settlement_payout
      entries are always excluded; negative balances carry forward)
    - pending_settlement_balance: net sum of ledger entries claimed by active items on
      pending or approved settlements
    - settled_payout_total: cumulative sum of recorded settlement_payout ledger entries
    """
    business = db.get(Business, business_id)
    if business is None:
        raise ValueError("Seller business not found")

    target_currency = (currency or business.currency).strip().upper()
    if target_currency != business.currency.upper():
        raise ValueError(
            f"Currency mismatch: seller operates in {business.currency}, requested {target_currency}"
        )

    rows = db.execute(
        select(
            SellerLedgerEntry.entry_type,
            func.coalesce(func.sum(SellerLedgerEntry.amount), 0),
        )
        .where(
            SellerLedgerEntry.business_id == business_id,
            SellerLedgerEntry.currency == target_currency,
        )
        .group_by(SellerLedgerEntry.entry_type)
    ).all()

    breakdown: dict[str, Decimal] = {t: Decimal("0.00") for t in LEDGER_ENTRY_TYPES}
    total_balance = Decimal("0.00")
    for entry_type, subtotal in rows:
        dec_sub = Decimal(str(subtotal)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        breakdown[entry_type] = dec_sub
        total_balance += dec_sub

    active_claimed_entry_ids = (
        select(SellerSettlementItem.ledger_entry_id)
        .join(
            SellerSettlement,
            SellerSettlement.id == SellerSettlementItem.settlement_id,
        )
        .where(
            SellerSettlementItem.is_active.is_(True),
            SellerSettlement.business_id == business_id,
            SellerSettlement.currency == target_currency,
            SellerSettlement.status.in_(("pending", "approved", "paid")),
        )
    )
    available_raw = db.execute(
        select(func.coalesce(func.sum(SellerLedgerEntry.amount), 0)).where(
            SellerLedgerEntry.business_id == business_id,
            SellerLedgerEntry.currency == target_currency,
            SellerLedgerEntry.entry_type != "settlement_payout",
            SellerLedgerEntry.id.not_in(active_claimed_entry_ids),
        )
    ).scalar_one()
    available_unsettled_balance = Decimal(str(available_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    reserved_entry_ids = (
        select(SellerSettlementItem.ledger_entry_id)
        .join(
            SellerSettlement,
            SellerSettlement.id == SellerSettlementItem.settlement_id,
        )
        .where(
            SellerSettlementItem.is_active.is_(True),
            SellerSettlement.business_id == business_id,
            SellerSettlement.currency == target_currency,
            SellerSettlement.status.in_(("pending", "approved")),
        )
    )
    pending_raw = db.execute(
        select(func.coalesce(func.sum(SellerLedgerEntry.amount), 0)).where(
            SellerLedgerEntry.business_id == business_id,
            SellerLedgerEntry.currency == target_currency,
            SellerLedgerEntry.entry_type != "settlement_payout",
            SellerLedgerEntry.id.in_(reserved_entry_ids),
        )
    ).scalar_one()
    pending_settlement_balance = Decimal(str(pending_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    return {
        "business_id": business_id,
        "currency": target_currency,
        "total_balance": total_balance.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "available_unsettled_balance": available_unsettled_balance,
        "pending_settlement_balance": pending_settlement_balance,
        "unsettled_balance": available_unsettled_balance,
        "settled_payout_total": breakdown["settlement_payout"],
        "breakdown": breakdown,
    }


def list_seller_ledger_entries(
    db: Session,
    *,
    business_id: UUID,
    entry_type: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List paginated immutable ledger entries isolated to a seller business."""
    query = db.query(SellerLedgerEntry).filter(
        SellerLedgerEntry.business_id == business_id
    )
    if entry_type:
        query = query.filter(SellerLedgerEntry.entry_type == entry_type)

    total = query.count()
    total_pages = ceil(total / page_size) if total else 0
    skip = (page - 1) * page_size
    if total == 0 or skip >= total:
        return {
            "items": [],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    items = (
        query.order_by(
            SellerLedgerEntry.created_at.desc(), SellerLedgerEntry.id.desc()
        )
        .offset(skip)
        .limit(page_size)
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }

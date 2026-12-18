from decimal import Decimal, ROUND_HALF_UP
from math import ceil
import uuid
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_ledger_entry import LEDGER_ENTRY_TYPES, SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import SellerSettlementItem
from app.models.user import User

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


def _require_marketplace_admin(actor_user: User | None) -> User:
    if actor_user is None or "MARKETPLACE_ADMIN" not in actor_user.role_names:
        raise PermissionError(
            "Only MARKETPLACE_ADMIN can authorize seller ledger adjustments"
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
    Commits atomically.
    """
    _require_marketplace_admin(actor_user)
    if not description or not description.strip():
        raise ValueError("Adjustment description is required for audit trail")

    try:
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
    """
    _require_marketplace_admin(actor_user)
    if not reason or not reason.strip():
        raise ValueError("Compensating entry reason is required")

    original = db.get(SellerLedgerEntry, original_entry_id)
    if original is None:
        raise ValueError("Original ledger entry not found")

    comp_amount = (
        -Decimal(str(original.amount))
        if amount is None
        else _require_decimal(amount, "amount")
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    try:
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
    Calculate currency-safe Decimal balances for a seller from immutable ledger entries.

    - total_balance: net sum of all ledger entries (including settlement_payouts)
    - unsettled_balance: net sum of eligible entries not yet linked to SellerSettlementItem
      (excluding settlement_payout entries)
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

    settled_entry_ids = select(SellerSettlementItem.ledger_entry_id)
    unsettled_raw = db.execute(
        select(func.coalesce(func.sum(SellerLedgerEntry.amount), 0)).where(
            SellerLedgerEntry.business_id == business_id,
            SellerLedgerEntry.currency == target_currency,
            SellerLedgerEntry.entry_type != "settlement_payout",
            SellerLedgerEntry.id.not_in(settled_entry_ids),
        )
    ).scalar_one()
    unsettled_balance = Decimal(str(unsettled_raw)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )

    return {
        "business_id": business_id,
        "currency": target_currency,
        "total_balance": total_balance.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "unsettled_balance": unsettled_balance,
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

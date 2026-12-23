from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.seller_ledger_entry import LEDGER_ENTRY_TYPES, SellerLedgerEntry
from app.models.seller_order import SellerOrder
from app.models.seller_settlement import (
    SETTLEMENT_STATUSES,
    SellerSettlement,
    SellerSettlementItem,
    normalize_payout_reference,
)
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.user import User
from app.services.business_notifications import notify_seller_settlement_paid_in_tx
from app.services.ledger_service import (
    MONEY_QUANT,
    _require_decimal,
    _require_marketplace_admin,
    get_seller_balance,
    post_ledger_entry,
)
from app.services.pagination import apply_sorting, paginate_select

logger = logging.getLogger(__name__)

_ACTIVE_CLAIM_STATUSES = ("pending", "approved", "paid")
_RESERVED_CLAIM_STATUSES = ("pending", "approved")
_MAX_NOTES_LEN = 2000


class SettlementNotFoundError(ValueError):
    """Raised when a target seller business, settlement, or ledger entry does not exist."""


class SettlementValidationError(ValueError):
    """Raised when settlement inputs, amounts, currency, or item selection violate business rules."""


class SettlementStateError(ValueError):
    """Raised when a settlement status transition or state precondition is invalid."""


class SettlementIdempotencyConflictError(SettlementStateError):
    """Raised when an idempotency key is reused with conflicting settlement parameters."""


class DuplicatePayoutReferenceError(SettlementStateError):
    """Raised when a confirmed payout reference (UTR) is already used by another paid settlement."""


class LedgerEntryAlreadyClaimedError(SettlementStateError):
    """Raised when an entry is already claimed by an active settlement item."""


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_currency(currency: str | None, *, expected: str | None = None) -> str:
    if currency is None:
        if expected is None:
            raise SettlementValidationError("currency is required")
        return expected.strip().upper()
    norm = currency.strip().upper()
    if len(norm) != 3 or not norm.isalpha():
        raise SettlementValidationError("currency must be a 3-letter ISO code")
    if expected is not None and norm != expected.strip().upper():
        raise SettlementValidationError(
            f"Currency mismatch: seller operates in {expected.strip().upper()}, got {norm}"
        )
    return norm


def _normalize_idempotency_key(key: str | None, *, required: bool) -> str | None:
    if key is None:
        if required:
            raise SettlementValidationError("idempotency_key is required")
        return None
    norm = key.strip()
    if not norm:
        raise SettlementValidationError("idempotency_key cannot be blank")
    if len(norm) > 120:
        raise SettlementValidationError("idempotency_key cannot exceed 120 characters")
    return norm


def _normalize_payout_method(payout_method: str | None) -> str:
    if payout_method is None or not payout_method.strip():
        raise SettlementValidationError("payout_method is required")
    norm = payout_method.strip().lower()
    if len(norm) > 50:
        raise SettlementValidationError("payout_method cannot exceed 50 characters")
    return norm


def _sanitize_notes(raw_text: str | None, *, max_len: int = _MAX_NOTES_LEN) -> str | None:
    if raw_text is None:
        return None
    text_val = str(raw_text).strip()
    if not text_val:
        return None
    lowered = text_val.lower()
    if (
        "traceback (most recent" in lowered
        or "sqlalchemy." in lowered
        or 'file "' in lowered
    ):
        return "Administrative note sanitized"
    scrubbed = re.sub(
        r"(?i)(rzp_[A-Za-z0-9_]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9._-]+|bearer\s+\S+|(?:secret|signature|password|token|api_key|key_secret|authorization|account_number|ifsc|cvv|\bpin)\s*[:=]\s*\S+)",
        "[REDACTED]",
        text_val,
    )
    return scrubbed[:max_len]


def _serialize_metadata_safe(raw_meta: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw_meta:
        return None
    blocked_substrings = (
        "password",
        "token",
        "secret",
        "signature",
        "authorization",
        "credential",
        "account_number",
        "ifsc",
        "iban",
        "routing",
        "upi_pin",
        "cvv",
        "pan",
    )
    safe: dict[str, Any] = {}
    for k, v in raw_meta.items():
        lk = str(k).lower()
        if any(b in lk for b in blocked_substrings):
            continue
        if isinstance(v, Decimal):
            safe[k] = str(v.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
        elif isinstance(v, UUID):
            safe[k] = str(v)
        elif isinstance(v, datetime):
            safe[k] = _normalize_utc(v).isoformat()
        elif isinstance(v, (str, int, float, bool)) or v is None:
            safe[k] = _sanitize_notes(v, max_len=300) if isinstance(v, str) else v
        elif isinstance(v, list):
            safe[k] = [str(item) if isinstance(item, (UUID, Decimal)) else item for item in v[:50]]
    return safe or None


def _summarize_entries(entries: Sequence[SellerLedgerEntry]) -> dict[str, Decimal]:
    """
    Summarize settlement ledger entries using Decimal ROUND_HALF_UP in ledger-signed form:
      - gross_amount: gross_earning + shipping_earning (>= 0)
      - commission_amount: marketplace_commission (-) + commission_reversal (+)
      - refund_amount: refund_debit (-)
      - adjustment_amount: seller_adjustment (+/-)
      - gateway_fee_amount: gateway_fee (-)
      - net_payout_amount: exact sum of all selected entries (gross + commission + refund + adjustment + gateway_fee)
    """
    gross = Decimal("0.00")
    commission = Decimal("0.00")
    refund = Decimal("0.00")
    adjustment = Decimal("0.00")
    gateway_fee = Decimal("0.00")
    total = Decimal("0.00")

    for entry in entries:
        amt = Decimal(str(entry.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        total += amt
        if entry.entry_type in {"gross_earning", "shipping_earning"}:
            gross += amt
        elif entry.entry_type in {"marketplace_commission", "commission_reversal"}:
            commission += amt
        elif entry.entry_type == "refund_debit":
            refund += amt
        elif entry.entry_type == "seller_adjustment":
            adjustment += amt
        elif entry.entry_type == "gateway_fee":
            gateway_fee += amt

    return {
        "gross_amount": gross.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "commission_amount": commission.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "refund_amount": refund.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "adjustment_amount": adjustment.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "gateway_fee_amount": gateway_fee.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
        "net_payout_amount": total.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP),
    }


def _generate_settlement_number() -> str:
    ts_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"SET-{ts_part}-{uuid4().hex[:10].upper()}"


def _enqueue_settlement_audit_outbox_in_tx(
    db: Session,
    *,
    idempotency_key: str,
    settlement_id: UUID | None,
    business_id: UUID,
    ledger_entry_id: UUID | None = None,
    admin_user_id: UUID | None,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    outcome: str,
    error_classification: str | None = None,
    notes: str | None = None,
    sanitized_metadata: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> SettlementAuditOutbox:
    """
    Idempotently insert a SettlementAuditOutbox row inside the caller's open transaction
    without committing, so audit events commit atomically with settlement state transitions.
    """
    ts = occurred_at or datetime.now(timezone.utc)
    values = {
        "id": uuid4(),
        "idempotency_key": idempotency_key[:180],
        "settlement_id": settlement_id,
        "business_id": business_id,
        "ledger_entry_id": ledger_entry_id,
        "admin_user_id": admin_user_id,
        "action_type": action_type[:40],
        "previous_status": previous_status[:30] if previous_status else None,
        "resulting_status": resulting_status[:30] if resulting_status else None,
        "outcome": outcome[:50],
        "error_classification": (
            error_classification[:100] if error_classification else None
        ),
        "notes": _sanitize_notes(notes, max_len=500),
        "sanitized_metadata": _serialize_metadata_safe(sanitized_metadata),
        "occurred_at": ts,
        "created_at": ts,
        "status": "pending",
        "delivered_at": None,
        "attempt_count": 0,
        "next_retry_at": None,
        "locked_until": None,
        "lease_token": None,
        "last_error": None,
    }

    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        stmt = (
            pg_insert(SettlementAuditOutbox)
            .values(**values)
            .on_conflict_do_nothing(
                constraint="uq_settlement_audit_outbox_idempotency_key"
            )
        )
        db.execute(stmt)
        db.flush()
    elif dialect_name == "sqlite":
        stmt = (
            sqlite_insert(SettlementAuditOutbox)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
        db.execute(stmt)
        db.flush()
    else:
        existing = db.execute(
            select(SettlementAuditOutbox).where(
                SettlementAuditOutbox.idempotency_key == values["idempotency_key"]
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        row = SettlementAuditOutbox(**values)
        db.add(row)
        db.flush()
        return row

    return db.execute(
        select(SettlementAuditOutbox).where(
            SettlementAuditOutbox.idempotency_key == values["idempotency_key"]
        )
    ).scalar_one()


def _persist_rejected_settlement_audit_safely(
    db: Session,
    *,
    settlement_id: UUID | None,
    business_id: UUID | None,
    admin_user_id: UUID | None,
    action_type: str,
    previous_status: str | None,
    resulting_status: str | None,
    outcome: str,
    error: Exception,
    notes: str | None = None,
    sanitized_metadata: dict[str, Any] | None = None,
) -> None:
    """
    Persist a rejected/failed administrative settlement attempt in a clean transaction after
    the primary financial transaction has rolled back. Never raises over the caller's error.
    """
    if business_id is None:
        return
    try:
        biz_exists = db.execute(
            select(Business.id).where(Business.id == business_id)
        ).scalar_one_or_none()
        if biz_exists is None:
            return
        safe_settlement_id = settlement_id
        if safe_settlement_id is not None:
            set_exists = db.execute(
                select(SellerSettlement.id).where(
                    SellerSettlement.id == safe_settlement_id
                )
            ).scalar_one_or_none()
            if set_exists is None:
                safe_settlement_id = None

        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=f"reject:{action_type}:{safe_settlement_id or business_id}:{uuid4()}",
            settlement_id=safe_settlement_id,
            business_id=business_id,
            admin_user_id=admin_user_id,
            action_type=action_type,
            previous_status=previous_status,
            resulting_status=resulting_status,
            outcome=outcome,
            error_classification=type(error).__name__,
            notes=notes,
            sanitized_metadata=sanitized_metadata,
        )
        db.commit()
    except Exception as audit_exc:
        db.rollback()
        logger.warning(
            "Rejected settlement audit outbox persistence failed: %s",
            type(audit_exc).__name__,
        )


def _load_locked_existing_settlement_hierarchy(
    db: Session,
    *,
    settlement_id: UUID,
    include_payout_ledger_entry: bool = False,
) -> tuple[
    Business,
    SellerSettlement,
    list[SellerLedgerEntry],
    list[SellerSettlementItem],
]:
    """
    Acquire row locks strictly in the canonical settlement hierarchy order:
      Business -> SellerSettlement -> SellerLedgerEntry (id ASC) -> SellerSettlementItem (id ASC).
    """
    target_biz_id = db.execute(
        select(SellerSettlement.business_id).where(SellerSettlement.id == settlement_id)
    ).scalar_one_or_none()
    if target_biz_id is None:
        raise SettlementNotFoundError("Seller settlement not found")

    business = db.execute(
        select(Business)
        .where(Business.id == target_biz_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if business is None:
        raise SettlementNotFoundError("Seller business not found")

    settlement = db.execute(
        select(SellerSettlement)
        .where(SellerSettlement.id == settlement_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    ).scalar_one_or_none()
    if settlement is None:
        raise SettlementNotFoundError("Seller settlement not found")

    # Lock linked SellerLedgerEntry rows (id ASC) BEFORE SellerSettlementItem rows (id ASC).
    item_entry_ids = (
        db.execute(
            select(SellerSettlementItem.ledger_entry_id)
            .where(SellerSettlementItem.settlement_id == settlement.id)
            .order_by(SellerSettlementItem.ledger_entry_id.asc())
        )
        .scalars()
        .all()
    )
    all_entry_ids = set(item_entry_ids)
    if include_payout_ledger_entry:
        payout_entry_ids = (
            db.execute(
                select(SellerLedgerEntry.id).where(
                    SellerLedgerEntry.business_id == settlement.business_id,
                    SellerLedgerEntry.source_type == "settlement",
                    SellerLedgerEntry.source_id == settlement.id,
                    SellerLedgerEntry.entry_type == "settlement_payout",
                )
            )
            .scalars()
            .all()
        )
        all_entry_ids.update(payout_entry_ids)

    entries: list[SellerLedgerEntry] = []
    if all_entry_ids:
        entries = (
            db.execute(
                select(SellerLedgerEntry)
                .where(SellerLedgerEntry.id.in_(sorted(all_entry_ids)))
                .order_by(SellerLedgerEntry.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )

    items = (
        db.execute(
            select(SellerSettlementItem)
            .where(SellerSettlementItem.settlement_id == settlement.id)
            .order_by(SellerSettlementItem.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    return business, settlement, entries, items


def _validate_settled_items_and_entries(
    settlement: SellerSettlement,
    items: Sequence[SellerSettlementItem],
    entries: Sequence[SellerLedgerEntry],
) -> None:
    if not items:
        raise SettlementStateError(
            "Settlement must contain at least one settlement item"
        )
    if any(not item.is_active or item.released_at is not None for item in items):
        raise SettlementStateError(
            "Settlement contains released or inactive settlement items"
        )

    entry_by_id = {entry.id: entry for entry in entries}
    item_entry_ids = {item.ledger_entry_id for item in items}
    if item_entry_ids != set(entry_by_id.keys()):
        raise SettlementStateError(
            "Settlement items do not match persisted ledger entries"
        )

    total = Decimal("0.00")
    for entry in entries:
        if entry.entry_type == "settlement_payout":
            raise SettlementValidationError(
                "settlement_payout ledger entry cannot belong to a settlement batch"
            )
        if entry.business_id != settlement.business_id:
            raise SettlementValidationError(
                "Settlement item ledger entry belongs to a different seller business"
            )
        if entry.currency.upper() != settlement.currency.upper():
            raise SettlementValidationError(
                "Settlement item ledger entry currency does not match settlement currency"
            )
        total += Decimal(str(entry.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    expected_payout = Decimal(str(settlement.net_payout_amount)).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    total = total.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if expected_payout <= Decimal("0.00") or total != expected_payout:
        raise SettlementStateError(
            f"Settlement amount integrity check failed: item sum {total} != settlement net_payout_amount {expected_payout}"
        )


def _classify_ledger_entries_for_settlement(
    db: Session,
    *,
    business_id: UUID,
    target_currency: str,
) -> tuple[list[SellerLedgerEntry], list[dict[str, Any]], dict[UUID, tuple[UUID, str]]]:
    """
    Partition all ledger entries for a seller business into:
      - eligible entries (ordered by created_at ASC, id ASC)
      - ineligible entries with structured reasons
      - active_claims map: ledger_entry_id -> (settlement_id, settlement_status)
    """
    all_entries = (
        db.execute(
            select(SellerLedgerEntry)
            .where(SellerLedgerEntry.business_id == business_id)
            .order_by(SellerLedgerEntry.created_at.asc(), SellerLedgerEntry.id.asc())
        )
        .scalars()
        .all()
    )

    active_claim_rows = db.execute(
        select(
            SellerSettlementItem.ledger_entry_id,
            SellerSettlement.id,
            SellerSettlement.status,
        )
        .join(
            SellerSettlement,
            SellerSettlement.id == SellerSettlementItem.settlement_id,
        )
        .where(
            SellerSettlementItem.is_active.is_(True),
            SellerSettlement.business_id == business_id,
            SellerSettlement.status.in_(_ACTIVE_CLAIM_STATUSES),
        )
    ).all()
    active_claims: dict[UUID, tuple[UUID, str]] = {
        row[0]: (row[1], row[2]) for row in active_claim_rows
    }

    eligible: list[SellerLedgerEntry] = []
    ineligible: list[dict[str, Any]] = []

    for entry in all_entries:
        reasons: list[str] = []
        blocking_settlement_id: UUID | None = None
        blocking_settlement_status: str | None = None

        if entry.entry_type == "settlement_payout":
            reasons.append("settlement_payout_entry")
        if entry.currency.upper() != target_currency:
            reasons.append("currency_mismatch")
        claim = active_claims.get(entry.id)
        if claim is not None:
            blocking_settlement_id, blocking_settlement_status = claim
            if blocking_settlement_status == "pending":
                reasons.append("claimed_by_pending_settlement")
            elif blocking_settlement_status == "approved":
                reasons.append("claimed_by_approved_settlement")
            else:
                reasons.append("already_settled_in_paid_batch")

        if reasons:
            ineligible.append(
                {
                    "id": entry.id,
                    "entry_type": entry.entry_type,
                    "amount": Decimal(str(entry.amount)).quantize(
                        MONEY_QUANT, rounding=ROUND_HALF_UP
                    ),
                    "currency": entry.currency,
                    "source_type": entry.source_type,
                    "source_id": entry.source_id,
                    "reasons": reasons,
                    "reason": reasons[0],
                    "blocking_settlement_id": blocking_settlement_id,
                    "blocking_settlement_status": blocking_settlement_status,
                    "created_at": entry.created_at,
                }
            )
        else:
            eligible.append(entry)

    return eligible, ineligible, active_claims


def _validate_explicit_entry_selection(
    *,
    requested_ids: Sequence[UUID],
    business_id: UUID,
    target_currency: str,
    eligible_entries: Sequence[SellerLedgerEntry],
    active_claims: dict[UUID, tuple[UUID, str]],
    db: Session,
) -> list[SellerLedgerEntry]:
    seen: set[UUID] = set()
    dup_ids: list[UUID] = []
    for eid in requested_ids:
        if eid in seen:
            dup_ids.append(eid)
        seen.add(eid)
    if dup_ids:
        raise SettlementValidationError("Duplicate ledger_entry_id values are not allowed")
    if not seen:
        raise SettlementValidationError("At least one ledger_entry_id must be selected")

    eligible_by_id = {entry.id: entry for entry in eligible_entries}
    missing_or_ineligible = [eid for eid in seen if eid not in eligible_by_id]
    if missing_or_ineligible:
        fetched = (
            db.execute(
                select(SellerLedgerEntry).where(
                    SellerLedgerEntry.id.in_(missing_or_ineligible)
                )
            )
            .scalars()
            .all()
        )
        fetched_map = {e.id: e for e in fetched}
        for eid in missing_or_ineligible:
            entry = fetched_map.get(eid)
            if entry is None or entry.business_id != business_id:
                raise SettlementValidationError(
                    f"Ledger entry {eid} not found for seller business"
                )
            if entry.currency.upper() != target_currency:
                raise SettlementValidationError(
                    f"Currency mismatch: ledger entry {eid} currency {entry.currency} != {target_currency}"
                )
            if entry.entry_type == "settlement_payout":
                raise SettlementValidationError(
                    "settlement_payout ledger entries cannot be included in a settlement"
                )
            if eid in active_claims:
                raise LedgerEntryAlreadyClaimedError(
                    f"Ledger entry {eid} is already claimed by an active settlement"
                )
            raise SettlementValidationError(
                f"Ledger entry {eid} is not eligible for settlement"
            )

    selected = [eligible_by_id[eid] for eid in sorted(seen)]

    # Prevent cherry-picking positive credits while omitting unsettled negative debits.
    omitted_debits = [
        entry
        for entry in eligible_entries
        if entry.id not in seen
        and Decimal(str(entry.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        < Decimal("0.00")
    ]
    if omitted_debits:
        raise SettlementValidationError(
            "Cannot omit eligible negative ledger entries; all unsettled debits must be included in the settlement batch"
        )

    return selected


def preview_seller_settlement(
    db: Session,
    *,
    business_id: UUID,
    currency: str | None = None,
    ledger_entry_ids: Sequence[UUID] | None = None,
    actor_user: User | None = None,
) -> dict[str, Any]:
    """
    Read-only settlement preview calculating seller balances, eligible/ineligible ledger
    entries (with explicit reasons), and the proposed settlement payout without mutating state.
    """
    if actor_user is not None:
        _require_marketplace_admin(actor_user, db=db)

    business = db.get(Business, business_id)
    if business is None:
        raise SettlementNotFoundError("Seller business not found")

    target_currency = _normalize_currency(currency, expected=business.currency)
    balance = get_seller_balance(
        db, business_id=business_id, currency=target_currency
    )

    reserved_rows = db.execute(
        select(
            SellerSettlement.status,
            func.coalesce(func.sum(SellerLedgerEntry.amount), 0),
        )
        .join(
            SellerSettlementItem,
            SellerSettlement.id == SellerSettlementItem.settlement_id,
        )
        .join(
            SellerLedgerEntry,
            SellerLedgerEntry.id == SellerSettlementItem.ledger_entry_id,
        )
        .where(
            SellerSettlement.business_id == business_id,
            SellerSettlement.currency == target_currency,
            SellerSettlement.status.in_(_RESERVED_CLAIM_STATUSES),
            SellerSettlementItem.is_active.is_(True),
            SellerLedgerEntry.entry_type != "settlement_payout",
        )
        .group_by(SellerSettlement.status)
    ).all()
    reserved_by_status = {
        row[0]: Decimal(str(row[1])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        for row in reserved_rows
    }
    existing_pending_balance = reserved_by_status.get("pending", Decimal("0.00"))
    existing_approved_balance = reserved_by_status.get("approved", Decimal("0.00"))

    eligible_entries, ineligible_entries, active_claims = (
        _classify_ledger_entries_for_settlement(
            db, business_id=business_id, target_currency=target_currency
        )
    )

    if ledger_entry_ids is not None:
        selected_entries = _validate_explicit_entry_selection(
            requested_ids=ledger_entry_ids,
            business_id=business_id,
            target_currency=target_currency,
            eligible_entries=eligible_entries,
            active_claims=active_claims,
            db=db,
        )
    else:
        selected_entries = list(eligible_entries)

    summary = _summarize_entries(selected_entries)
    selected_net = summary["net_payout_amount"]

    if not selected_entries:
        can_settle = False
        proposed_amount: Decimal | None = None
        ineligibility_reason: str | None = "No eligible unsettled ledger entries available"
    elif selected_net <= Decimal("0.00"):
        can_settle = False
        proposed_amount = None
        ineligibility_reason = (
            "Available unsettled balance is zero or negative and carries forward"
        )
    elif selected_net > balance["available_unsettled_balance"]:
        can_settle = False
        proposed_amount = None
        ineligibility_reason = (
            "Selected entries exceed available unsettled balance"
        )
    else:
        can_settle = True
        proposed_amount = selected_net
        ineligibility_reason = None

    return {
        "business_id": business_id,
        "currency": target_currency,
        "total_ledger_balance": balance["total_balance"],
        "available_unsettled_balance": balance["available_unsettled_balance"],
        "existing_pending_settlement_balance": existing_pending_balance,
        "existing_approved_settlement_balance": existing_approved_balance,
        "pending_settlement_balance": balance["pending_settlement_balance"],
        "previously_paid_payout_total": balance["settled_payout_total"],
        "proposed_settlement_amount": proposed_amount,
        "selected_net_amount": selected_net,
        "can_settle": can_settle,
        "ineligibility_reason": ineligibility_reason,
        "summary": summary,
        "eligible_ledger_entries": [
            {
                "id": entry.id,
                "entry_type": entry.entry_type,
                "amount": Decimal(str(entry.amount)).quantize(
                    MONEY_QUANT, rounding=ROUND_HALF_UP
                ),
                "currency": entry.currency,
                "source_type": entry.source_type,
                "source_id": entry.source_id,
                "seller_order_id": entry.seller_order_id,
                "payment_id": entry.payment_id,
                "refund_id": entry.refund_id,
                "description": entry.description,
                "created_at": entry.created_at,
            }
            for entry in selected_entries
        ],
        "ineligible_ledger_entries": ineligible_entries,
    }


def create_seller_settlement_with_status(
    db: Session,
    *,
    business_id: UUID,
    actor_user: User,
    idempotency_key: str,
    currency: str | None = None,
    ledger_entry_ids: Sequence[UUID] | None = None,
    notes: str | None = None,
) -> tuple[SellerSettlement, bool]:
    """
    Atomically create a pending SellerSettlement claiming eligible unsettled ledger entries,
    returning `(settlement, created)` where `created=False` indicates an idempotent replay.

    Lock order:
      Business -> SellerSettlement (idempotency check) -> SellerLedgerEntry (id ASC)
      -> SellerSettlementItem (id ASC) -> SettlementAuditOutbox.
    """
    _require_marketplace_admin(actor_user, db=db)
    norm_key = _normalize_idempotency_key(idempotency_key, required=True)
    clean_notes = _sanitize_notes(notes)

    requested_ids: set[UUID] | None = None
    if ledger_entry_ids is not None:
        seen: set[UUID] = set()
        for eid in ledger_entry_ids:
            if eid in seen:
                raise SettlementValidationError(
                    "Duplicate ledger_entry_id values are not allowed"
                )
            seen.add(eid)
        if not seen:
            raise SettlementValidationError(
                "At least one ledger_entry_id must be selected"
            )
        requested_ids = seen

    target_currency_hint = (
        _normalize_currency(currency) if currency is not None else None
    )

    try:
        # 1. Acquire Business row lock first (head of settlement lock hierarchy).
        business = db.execute(
            select(Business)
            .where(Business.id == business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if business is None:
            raise SettlementNotFoundError("Seller business not found")

        target_currency = _normalize_currency(
            target_currency_hint, expected=business.currency
        )

        # 2. Check existing idempotent settlement under Business lock.
        existing = db.execute(
            select(SellerSettlement)
            .where(
                SellerSettlement.business_id == business.id,
                SellerSettlement.idempotency_key == norm_key,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if existing is not None:
            existing_items = (
                db.execute(
                    select(SellerSettlementItem)
                    .where(SellerSettlementItem.settlement_id == existing.id)
                    .order_by(SellerSettlementItem.id.asc())
                )
                .scalars()
                .all()
            )
            if existing.currency.upper() != target_currency:
                raise SettlementIdempotencyConflictError(
                    "Idempotency key already used for a different currency"
                )
            if clean_notes != existing.notes:
                raise SettlementIdempotencyConflictError(
                    "Idempotency key already used with different notes"
                )
            if requested_ids is not None:
                existing_entry_ids = {it.ledger_entry_id for it in existing_items}
                if requested_ids != existing_entry_ids:
                    raise SettlementIdempotencyConflictError(
                        "Idempotency key already used with different ledger entries"
                    )
            db.commit()
            db.refresh(existing)
            return existing, False

        # 3. Query active claimed ledger entries & lock all eligible ledger entries in id ASC order.
        active_claimed_subq = (
            select(SellerSettlementItem.ledger_entry_id)
            .join(
                SellerSettlement,
                SellerSettlement.id == SellerSettlementItem.settlement_id,
            )
            .where(
                SellerSettlementItem.is_active.is_(True),
                SellerSettlement.business_id == business.id,
                SellerSettlement.currency == target_currency,
                SellerSettlement.status.in_(_ACTIVE_CLAIM_STATUSES),
            )
        )
        eligible_entries = (
            db.execute(
                select(SellerLedgerEntry)
                .where(
                    SellerLedgerEntry.business_id == business.id,
                    SellerLedgerEntry.currency == target_currency,
                    SellerLedgerEntry.entry_type != "settlement_payout",
                    SellerLedgerEntry.id.not_in(active_claimed_subq),
                )
                .order_by(SellerLedgerEntry.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        )

        # Re-read active claims after locking ledger rows so selection cannot see stale state.
        _, _, active_claims = _classify_ledger_entries_for_settlement(
            db, business_id=business.id, target_currency=target_currency
        )

        if requested_ids is not None:
            selected_entries = _validate_explicit_entry_selection(
                requested_ids=sorted(requested_ids),
                business_id=business.id,
                target_currency=target_currency,
                eligible_entries=eligible_entries,
                active_claims=active_claims,
                db=db,
            )
        else:
            selected_entries = list(eligible_entries)

        if not selected_entries:
            raise SettlementValidationError(
                "No eligible unsettled ledger entries available for settlement"
            )

        available_total = sum(
            (
                Decimal(str(e.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                for e in eligible_entries
            ),
            Decimal("0.00"),
        ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        summary = _summarize_entries(selected_entries)
        net_payout = summary["net_payout_amount"]

        if net_payout <= Decimal("0.00"):
            raise SettlementValidationError(
                f"Cannot create settlement with non-positive net payout ({net_payout}); negative balance carries forward"
            )
        if net_payout > available_total:
            raise SettlementValidationError(
                f"Selected payout ({net_payout}) exceeds available unsettled balance ({available_total})"
            )

        # 4. Create pending SellerSettlement and child SellerSettlementItem rows.
        settlement = SellerSettlement(
            business_id=business.id,
            settlement_number=_generate_settlement_number(),
            idempotency_key=norm_key,
            currency=target_currency,
            gross_amount=summary["gross_amount"],
            commission_amount=summary["commission_amount"],
            refund_amount=summary["refund_amount"],
            adjustment_amount=summary["adjustment_amount"],
            gateway_fee_amount=summary["gateway_fee_amount"],
            net_payout_amount=net_payout,
            status="pending",
            notes=clean_notes,
            created_by_user_id=actor_user.id,
            version=1,
            is_legacy=False,
        )
        db.add(settlement)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise SettlementIdempotencyConflictError(
                "Settlement creation conflicted with existing settlement record"
            ) from exc

        for entry in sorted(selected_entries, key=lambda e: e.id):
            db.add(
                SellerSettlementItem(
                    settlement_id=settlement.id,
                    ledger_entry_id=entry.id,
                    is_active=True,
                )
            )
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise LedgerEntryAlreadyClaimedError(
                "One or more ledger entries are already claimed by an active settlement"
            ) from exc

        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=f"settlement_create:{settlement.id}",
            settlement_id=settlement.id,
            business_id=business.id,
            admin_user_id=actor_user.id,
            action_type="settlement_create",
            previous_status=None,
            resulting_status="pending",
            outcome="created",
            notes=clean_notes,
            sanitized_metadata={
                "settlement_number": settlement.settlement_number,
                "currency": settlement.currency,
                "net_payout_amount": net_payout,
                "item_count": len(selected_entries),
            },
        )
        db.commit()
        db.refresh(settlement)
        return settlement, True

    except (
        SettlementValidationError,
        SettlementIdempotencyConflictError,
        LedgerEntryAlreadyClaimedError,
    ) as exc:
        db.rollback()
        if not isinstance(exc, SettlementIdempotencyConflictError):
            _persist_rejected_settlement_audit_safely(
                db,
                settlement_id=None,
                business_id=business_id,
                admin_user_id=actor_user.id,
                action_type="settlement_create",
                previous_status=None,
                resulting_status=None,
                outcome="rejected",
                error=exc,
                notes=clean_notes,
                sanitized_metadata={
                    "currency": target_currency_hint,
                    "idempotency_key": norm_key,
                },
            )
        raise
    except Exception:
        db.rollback()
        raise


def create_seller_settlement(
    db: Session,
    *,
    business_id: UUID,
    actor_user: User,
    idempotency_key: str,
    currency: str | None = None,
    ledger_entry_ids: Sequence[UUID] | None = None,
    notes: str | None = None,
) -> SellerSettlement:
    """Create (or idempotently replay) a pending SellerSettlement and return the settlement row."""
    settlement, _ = create_seller_settlement_with_status(
        db,
        business_id=business_id,
        actor_user=actor_user,
        idempotency_key=idempotency_key,
        currency=currency,
        ledger_entry_ids=ledger_entry_ids,
        notes=notes,
    )
    return settlement


def approve_seller_settlement(
    db: Session,
    *,
    settlement_id: UUID,
    actor_user: User,
    expected_version: int | None = None,
    idempotency_key: str | None = None,
    notes: str | None = None,
) -> SellerSettlement:
    """
    Transition a pending settlement to approved under strict Business -> SellerSettlement
    -> SellerLedgerEntry -> SellerSettlementItem locks. Idempotent on retry when already approved.
    """
    _require_marketplace_admin(actor_user, db=db)
    norm_key = _normalize_idempotency_key(idempotency_key, required=False)
    clean_notes = _sanitize_notes(notes)
    biz_id_snapshot: UUID | None = None
    prev_status_snapshot: str | None = None

    try:
        business, settlement, entries, items = _load_locked_existing_settlement_hierarchy(
            db, settlement_id=settlement_id
        )
        biz_id_snapshot = business.id
        prev_status_snapshot = settlement.status

        if settlement.status == "approved":
            if expected_version is not None and settlement.version != expected_version:
                replay_outbox = None
                if norm_key is not None:
                    replay_outbox = db.execute(
                        select(SettlementAuditOutbox).where(
                            SettlementAuditOutbox.idempotency_key
                            == f"settlement_approve:{settlement.id}:{norm_key}"
                        )
                    ).scalar_one_or_none()
                if replay_outbox is None:
                    raise SettlementStateError(
                        f"Stale settlement version: expected {expected_version}, found {settlement.version}"
                    )
            _validate_settled_items_and_entries(settlement, items, entries)
            db.commit()
            db.refresh(settlement)
            return settlement

        if settlement.status != "pending":
            raise SettlementStateError(
                f"Cannot approve settlement in '{settlement.status}' status"
            )

        if expected_version is not None and settlement.version != expected_version:
            raise SettlementStateError(
                f"Stale settlement version: expected {expected_version}, found {settlement.version}"
            )

        if settlement.currency.upper() != business.currency.upper():
            raise SettlementValidationError(
                f"Currency mismatch: settlement {settlement.currency} != seller {business.currency}"
            )

        _validate_settled_items_and_entries(settlement, items, entries)

        balance = get_seller_balance(
            db,
            business_id=settlement.business_id,
            currency=settlement.currency,
        )
        if balance["available_unsettled_balance"] < Decimal("0.00"):
            raise SettlementStateError(
                f"Cannot approve settlement while seller has negative available unsettled balance "
                f"({balance['available_unsettled_balance']} {settlement.currency}); "
                "fail this settlement so unsettled debits carry forward into a recomputed batch"
            )

        ts = datetime.now(timezone.utc)
        settlement.status = "approved"
        settlement.approved_by_user_id = actor_user.id
        settlement.approved_at = ts
        settlement.version = int(settlement.version or 1) + 1
        if clean_notes is not None:
            settlement.notes = clean_notes

        db.flush()

        audit_key = (
            f"settlement_approve:{settlement.id}:{norm_key}"
            if norm_key is not None
            else f"settlement_approve:{settlement.id}"
        )
        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=audit_key,
            settlement_id=settlement.id,
            business_id=settlement.business_id,
            admin_user_id=actor_user.id,
            action_type="settlement_approve",
            previous_status="pending",
            resulting_status="approved",
            outcome="approved",
            notes=clean_notes,
            sanitized_metadata={
                "settlement_number": settlement.settlement_number,
                "currency": settlement.currency,
                "net_payout_amount": settlement.net_payout_amount,
                "version": settlement.version,
            },
            occurred_at=ts,
        )
        db.commit()
        db.refresh(settlement)
        return settlement

    except (SettlementStateError, SettlementValidationError) as exc:
        db.rollback()
        _persist_rejected_settlement_audit_safely(
            db,
            settlement_id=settlement_id,
            business_id=biz_id_snapshot,
            admin_user_id=actor_user.id,
            action_type="settlement_approve",
            previous_status=prev_status_snapshot,
            resulting_status=prev_status_snapshot,
            outcome="rejected",
            error=exc,
            notes=clean_notes,
        )
        raise
    except Exception:
        db.rollback()
        raise


def fail_seller_settlement(
    db: Session,
    *,
    settlement_id: UUID,
    actor_user: User,
    reason: str,
    expected_version: int | None = None,
    idempotency_key: str | None = None,
) -> SellerSettlement:
    """
    Transition a pending or approved settlement to terminal 'failed', releasing all active
    SellerSettlementItems in the same transaction so funds return to unsettled availability.
    """
    _require_marketplace_admin(actor_user, db=db)
    norm_key = _normalize_idempotency_key(idempotency_key, required=False)
    clean_reason = _sanitize_notes(reason, max_len=_MAX_NOTES_LEN)
    if not clean_reason:
        raise SettlementValidationError("failure reason is required")

    biz_id_snapshot: UUID | None = None
    prev_status_snapshot: str | None = None

    try:
        business, settlement, _, items = _load_locked_existing_settlement_hierarchy(
            db, settlement_id=settlement_id
        )
        biz_id_snapshot = business.id
        prev_status_snapshot = settlement.status

        if settlement.status == "failed":
            if expected_version is not None and settlement.version != expected_version:
                replay_outbox = None
                if norm_key is not None:
                    replay_outbox = db.execute(
                        select(SettlementAuditOutbox).where(
                            SettlementAuditOutbox.idempotency_key
                            == f"settlement_fail:{settlement.id}:{norm_key}"
                        )
                    ).scalar_one_or_none()
                if replay_outbox is None:
                    raise SettlementStateError(
                        f"Stale settlement version: expected {expected_version}, found {settlement.version}"
                    )
            if any(it.is_active for it in items):
                raise SettlementStateError(
                    "Failed settlement has inconsistent active items"
                )
            db.commit()
            db.refresh(settlement)
            return settlement

        if settlement.status == "paid":
            raise SettlementStateError(
                "Cannot fail a paid settlement; record a corrective ledger adjustment instead"
            )

        if settlement.status not in {"pending", "approved"}:
            raise SettlementStateError(
                f"Cannot fail settlement in '{settlement.status}' status"
            )

        if expected_version is not None and settlement.version != expected_version:
            raise SettlementStateError(
                f"Stale settlement version: expected {expected_version}, found {settlement.version}"
            )

        ts = datetime.now(timezone.utc)
        previous_status = settlement.status
        settlement.status = "failed"
        settlement.failed_by_user_id = actor_user.id
        settlement.failed_at = ts
        settlement.failure_reason = clean_reason
        settlement.version = int(settlement.version or 1) + 1

        # Flush parent failure transition FIRST so PostgreSQL trigger activates tx failure marker
        # before releasing child SellerSettlementItem rows in the same transaction.
        db.flush()

        released_count = 0
        for item in items:
            if item.is_active:
                item.is_active = False
                item.released_at = ts
                released_count += 1
        db.flush()

        audit_key = (
            f"settlement_fail:{settlement.id}:{norm_key}"
            if norm_key is not None
            else f"settlement_fail:{settlement.id}"
        )
        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=audit_key,
            settlement_id=settlement.id,
            business_id=settlement.business_id,
            admin_user_id=actor_user.id,
            action_type="settlement_fail",
            previous_status=previous_status,
            resulting_status="failed",
            outcome="failed",
            notes=clean_reason,
            sanitized_metadata={
                "settlement_number": settlement.settlement_number,
                "released_item_count": released_count,
                "version": settlement.version,
            },
            occurred_at=ts,
        )
        db.commit()
        db.refresh(settlement)
        return settlement

    except (SettlementStateError, SettlementValidationError) as exc:
        db.rollback()
        _persist_rejected_settlement_audit_safely(
            db,
            settlement_id=settlement_id,
            business_id=biz_id_snapshot,
            admin_user_id=actor_user.id,
            action_type="settlement_fail",
            previous_status=prev_status_snapshot,
            resulting_status=prev_status_snapshot,
            outcome="rejected",
            error=exc,
            notes=clean_reason,
        )
        raise
    except Exception:
        db.rollback()
        raise


def mark_seller_settlement_paid(
    db: Session,
    *,
    settlement_id: UUID,
    actor_user: User,
    payout_method: str,
    payout_reference: str,
    paid_at: datetime | None = None,
    expected_version: int | None = None,
    idempotency_key: str | None = None,
    notes: str | None = None,
) -> SellerSettlement:
    """
    Record an externally completed bank/manual payout on an approved settlement and atomically
    post one immutable settlement_payout (-net_payout_amount) SellerLedgerEntry.
    """
    _require_marketplace_admin(actor_user, db=db)
    norm_method = _normalize_payout_method(payout_method)
    try:
        norm_ref = normalize_payout_reference(payout_reference)
    except ValueError as exc:
        raise SettlementValidationError(str(exc)) from exc
    if norm_ref is None:
        raise SettlementValidationError("payout_reference is required")
    norm_key = _normalize_idempotency_key(idempotency_key, required=False)
    clean_notes = _sanitize_notes(notes)

    biz_id_snapshot: UUID | None = None
    prev_status_snapshot: str | None = None

    try:
        business, settlement, entries, items = _load_locked_existing_settlement_hierarchy(
            db, settlement_id=settlement_id
        )
        biz_id_snapshot = business.id
        prev_status_snapshot = settlement.status

        if settlement.status == "paid":
            existing_ref = normalize_payout_reference(settlement.payout_reference)
            existing_method = (settlement.payout_method or "").strip().lower()
            if existing_ref == norm_ref and existing_method == norm_method:
                if expected_version is not None and settlement.version != expected_version:
                    replay_outbox = None
                    if norm_key is not None:
                        replay_outbox = db.execute(
                            select(SettlementAuditOutbox).where(
                                SettlementAuditOutbox.idempotency_key
                                == f"settlement_pay:{settlement.id}:{norm_key}"
                            )
                        ).scalar_one_or_none()
                    if replay_outbox is None:
                        raise SettlementStateError(
                            f"Stale settlement version: expected {expected_version}, found {settlement.version}"
                        )
                # Ensure the deterministic payout ledger row is present idempotently on replay.
                payout_amt = -Decimal(str(settlement.net_payout_amount)).quantize(
                    MONEY_QUANT, rounding=ROUND_HALF_UP
                )
                post_ledger_entry(
                    db,
                    business_id=settlement.business_id,
                    entry_type="settlement_payout",
                    amount=payout_amt,
                    currency=settlement.currency,
                    source_type="settlement",
                    source_id=settlement.id,
                    description=(
                        f"Settlement payout {settlement.settlement_number} "
                        f"({existing_method}, ref {existing_ref})"
                    ),
                    created_by_user_id=settlement.paid_by_user_id or actor_user.id,
                )
                db.commit()
                db.refresh(settlement)
                return settlement
            raise SettlementStateError(
                "Settlement is already paid with different payout details"
            )

        if settlement.status == "failed":
            raise SettlementStateError("Cannot mark a failed settlement as paid")

        if settlement.status != "approved":
            raise SettlementStateError(
                f"Settlement must be approved before marking paid (current status: '{settlement.status}')"
            )

        if expected_version is not None and settlement.version != expected_version:
            raise SettlementStateError(
                f"Stale settlement version: expected {expected_version}, found {settlement.version}"
            )

        if settlement.currency.upper() != business.currency.upper():
            raise SettlementValidationError(
                f"Currency mismatch: settlement {settlement.currency} != seller {business.currency}"
            )

        _validate_settled_items_and_entries(settlement, items, entries)

        balance = get_seller_balance(
            db,
            business_id=settlement.business_id,
            currency=settlement.currency,
        )
        if balance["available_unsettled_balance"] < Decimal("0.00"):
            raise SettlementStateError(
                f"Cannot mark settlement paid while seller has negative available unsettled balance "
                f"({balance['available_unsettled_balance']} {settlement.currency}); "
                "fail this settlement so unsettled debits carry forward into a recomputed batch"
            )

        # Check global payout reference uniqueness prior to flushing.
        conflicting_id = db.execute(
            select(SellerSettlement.id)
            .where(
                SellerSettlement.id != settlement.id,
                SellerSettlement.status == "paid",
                SellerSettlement.payout_reference.is_not(None),
                func.upper(func.trim(SellerSettlement.payout_reference)) == norm_ref,
            )
            .limit(1)
        ).scalar_one_or_none()
        if conflicting_id is not None:
            raise DuplicatePayoutReferenceError(
                f"Payout reference '{norm_ref}' is already recorded on another paid settlement"
            )

        ts_paid = _normalize_utc(paid_at) if paid_at is not None else datetime.now(timezone.utc)

        settlement.status = "paid"
        settlement.payout_method = norm_method
        settlement.payout_reference = norm_ref
        settlement.paid_by_user_id = actor_user.id
        settlement.paid_at = ts_paid
        settlement.version = int(settlement.version or 1) + 1
        if clean_notes is not None:
            settlement.notes = clean_notes

        try:
            db.flush()
        except IntegrityError as exc:
            raise DuplicatePayoutReferenceError(
                f"Payout reference '{norm_ref}' conflicts with another confirmed settlement"
            ) from exc

        payout_amount = -Decimal(str(settlement.net_payout_amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        payout_entry, _ = post_ledger_entry(
            db,
            business_id=settlement.business_id,
            entry_type="settlement_payout",
            amount=payout_amount,
            currency=settlement.currency,
            source_type="settlement",
            source_id=settlement.id,
            description=(
                f"Settlement payout {settlement.settlement_number} "
                f"({norm_method}, ref {norm_ref})"
            ),
            created_by_user_id=actor_user.id,
        )

        audit_key = (
            f"settlement_pay:{settlement.id}:{norm_key}"
            if norm_key is not None
            else f"settlement_pay:{settlement.id}"
        )
        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=audit_key,
            settlement_id=settlement.id,
            business_id=settlement.business_id,
            ledger_entry_id=payout_entry.id,
            admin_user_id=actor_user.id,
            action_type="settlement_pay",
            previous_status="approved",
            resulting_status="paid",
            outcome="paid",
            notes=clean_notes,
            sanitized_metadata={
                "settlement_number": settlement.settlement_number,
                "currency": settlement.currency,
                "net_payout_amount": settlement.net_payout_amount,
                "payout_method": norm_method,
                "version": settlement.version,
            },
            occurred_at=ts_paid,
        )
        notify_seller_settlement_paid_in_tx(db, settlement)
        db.commit()
        db.refresh(settlement)
        return settlement

    except (
        DuplicatePayoutReferenceError,
        SettlementStateError,
        SettlementValidationError,
    ) as exc:
        db.rollback()
        _persist_rejected_settlement_audit_safely(
            db,
            settlement_id=settlement_id,
            business_id=biz_id_snapshot,
            admin_user_id=actor_user.id,
            action_type="settlement_pay",
            previous_status=prev_status_snapshot,
            resulting_status=prev_status_snapshot,
            outcome="rejected",
            error=exc,
            notes=clean_notes,
            sanitized_metadata={"payout_method": norm_method},
        )
        raise
    except Exception:
        db.rollback()
        raise


def reverse_paid_settlement_via_adjustment(
    db: Session,
    *,
    settlement_id: UUID,
    reason: str,
    actor_user: User,
    idempotency_key: str | None = None,
) -> SellerLedgerEntry:
    """
    Compensate an incorrectly marked 'paid' settlement (when money was not externally sent)
    without mutating or deleting historical SellerSettlement or SellerLedgerEntry records.

    Posts one idempotent positive seller_adjustment (+net_payout_amount) crediting the seller's
    available unsettled balance so the funds become eligible for a replacement settlement.
    """
    _require_marketplace_admin(actor_user, db=db)
    norm_key = _normalize_idempotency_key(idempotency_key, required=False)
    clean_reason = _sanitize_notes(reason, max_len=_MAX_NOTES_LEN)
    if not clean_reason:
        raise SettlementValidationError("Reversal reason is required")

    biz_id_snapshot: UUID | None = None
    prev_status_snapshot: str | None = None

    try:
        business, settlement, entries, _ = _load_locked_existing_settlement_hierarchy(
            db,
            settlement_id=settlement_id,
            include_payout_ledger_entry=True,
        )
        biz_id_snapshot = business.id
        prev_status_snapshot = settlement.status

        if settlement.status != "paid":
            raise SettlementStateError(
                f"Only paid settlements can be compensated via settlement reversal (current: '{settlement.status}')"
            )

        payout_entry = next(
            (
                e
                for e in entries
                if e.business_id == settlement.business_id
                and e.source_type == "settlement"
                and e.source_id == settlement.id
                and e.entry_type == "settlement_payout"
            ),
            None,
        )
        if payout_entry is None:
            raise SettlementValidationError(
                "Paid settlement has no associated settlement_payout ledger entry to reverse"
            )

        credit_amount = -Decimal(str(payout_entry.amount)).quantize(
            MONEY_QUANT, rounding=ROUND_HALF_UP
        )
        comp_entry, _ = post_ledger_entry(
            db,
            business_id=settlement.business_id,
            entry_type="seller_adjustment",
            amount=credit_amount,
            currency=payout_entry.currency,
            source_type="settlement_reversal",
            source_id=settlement.id,
            description=(
                f"Compensating reversal for paid settlement {settlement.settlement_number}: {clean_reason}"
            ),
            created_by_user_id=actor_user.id,
        )

        audit_key = (
            f"settlement_reverse:{settlement.id}:{norm_key}"
            if norm_key is not None
            else f"settlement_reverse:{settlement.id}"
        )
        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=audit_key,
            settlement_id=settlement.id,
            business_id=settlement.business_id,
            ledger_entry_id=comp_entry.id,
            admin_user_id=actor_user.id,
            action_type="settlement_reverse",
            previous_status="paid",
            resulting_status="paid",
            outcome="compensated",
            notes=clean_reason,
            sanitized_metadata={
                "settlement_number": settlement.settlement_number,
                "currency": comp_entry.currency,
                "compensation_amount": credit_amount,
            },
        )
        db.commit()
        db.refresh(comp_entry)
        return comp_entry

    except (SettlementStateError, SettlementValidationError) as exc:
        db.rollback()
        _persist_rejected_settlement_audit_safely(
            db,
            settlement_id=settlement_id,
            business_id=biz_id_snapshot,
            admin_user_id=actor_user.id,
            action_type="settlement_reverse",
            previous_status=prev_status_snapshot,
            resulting_status=prev_status_snapshot,
            outcome="rejected",
            error=exc,
            notes=clean_reason,
        )
        raise
    except Exception:
        db.rollback()
        raise


def record_settlement_correction_adjustment_with_status(
    db: Session,
    *,
    business_id: UUID,
    amount: Decimal,
    currency: str,
    description: str,
    actor_user: User,
    settlement_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    reference_id: UUID | None = None,
    idempotency_key: str | None = None,
) -> tuple[SellerLedgerEntry, bool]:
    """
    Record an admin-authorized corrective credit (+) or debit (-) adjustment (such as recovering
    an external overpayment) under canonical Business -> SellerSettlement -> SellerLedgerEntry
    locking with atomic SettlementAuditOutbox emission, returning `(entry, created)`.
    """
    _require_marketplace_admin(actor_user, db=db)
    quant_amount = _require_decimal(amount, "amount").quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    if quant_amount == Decimal("0.00"):
        raise SettlementValidationError("Adjustment amount cannot be zero")
    clean_desc = _sanitize_notes(description, max_len=500)
    if not clean_desc:
        raise SettlementValidationError("Adjustment description is required")
    norm_key = _normalize_idempotency_key(idempotency_key, required=False)

    try:
        business = db.execute(
            select(Business)
            .where(Business.id == business_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if business is None:
            raise SettlementNotFoundError("Seller business not found")

        target_currency = _normalize_currency(currency, expected=business.currency)
        settlement: SellerSettlement | None = None
        if settlement_id is not None:
            settlement = db.execute(
                select(SellerSettlement)
                .where(
                    SellerSettlement.id == settlement_id,
                    SellerSettlement.business_id == business.id,
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            ).scalar_one_or_none()
            if settlement is None:
                raise SettlementNotFoundError(
                    "Referenced settlement not found for seller business"
                )
            if settlement.currency.upper() != target_currency:
                raise SettlementValidationError(
                    f"Currency mismatch: settlement operates in {settlement.currency}, got {target_currency}"
                )

        if seller_order_id is not None:
            seller_order = db.get(SellerOrder, seller_order_id)
            if seller_order is None:
                raise SettlementValidationError("Referenced seller_order_id does not exist")
            if seller_order.business_id != business.id:
                raise SettlementValidationError(
                    "Referenced seller_order_id belongs to a different seller business"
                )

        if norm_key is not None:
            replay_outbox = db.execute(
                select(SettlementAuditOutbox).where(
                    SettlementAuditOutbox.idempotency_key
                    == f"seller_adjustment:{business.id}:{norm_key}",
                    SettlementAuditOutbox.outcome == "recorded",
                )
            ).scalar_one_or_none()
            if replay_outbox is not None and replay_outbox.ledger_entry_id is not None:
                existing_entry = db.get(SellerLedgerEntry, replay_outbox.ledger_entry_id)
                if existing_entry is not None:
                    expected_desc = (
                        f"[{settlement.settlement_number}] {clean_desc}"
                        if settlement is not None
                        else clean_desc
                    )
                    existing_amt = Decimal(str(existing_entry.amount)).quantize(
                        MONEY_QUANT, rounding=ROUND_HALF_UP
                    )
                    if (
                        existing_amt != quant_amount
                        or existing_entry.currency.upper() != target_currency
                        or (existing_entry.description or "") != expected_desc
                        or (
                            reference_id is not None
                            and existing_entry.source_id != reference_id
                        )
                        or (
                            seller_order_id is not None
                            and existing_entry.seller_order_id != seller_order_id
                        )
                    ):
                        raise SettlementIdempotencyConflictError(
                            "Adjustment idempotency_key already used with conflicting parameters"
                        )
                    db.commit()
                    db.refresh(existing_entry)
                    return existing_entry, False

        source_id = reference_id or uuid4()
        entry, created = post_ledger_entry(
            db,
            business_id=business.id,
            entry_type="seller_adjustment",
            amount=quant_amount,
            currency=target_currency,
            source_type="admin_adjustment",
            source_id=source_id,
            seller_order_id=seller_order_id,
            description=(
                f"[{settlement.settlement_number}] {clean_desc}"
                if settlement is not None
                else clean_desc
            ),
            created_by_user_id=actor_user.id,
        )
        if not created:
            expected_desc = (
                f"[{settlement.settlement_number}] {clean_desc}"
                if settlement is not None
                else clean_desc
            )
            existing_amt = Decimal(str(entry.amount)).quantize(
                MONEY_QUANT, rounding=ROUND_HALF_UP
            )
            if (
                existing_amt != quant_amount
                or entry.currency.upper() != target_currency
                or (entry.description or "") != expected_desc
            ):
                raise SettlementIdempotencyConflictError(
                    "Adjustment reference_id already used with conflicting parameters"
                )

        audit_key = (
            f"seller_adjustment:{business.id}:{norm_key}"
            if norm_key is not None
            else f"seller_adjustment:{entry.id}"
        )
        _enqueue_settlement_audit_outbox_in_tx(
            db,
            idempotency_key=audit_key,
            settlement_id=settlement.id if settlement is not None else None,
            business_id=business.id,
            ledger_entry_id=entry.id,
            admin_user_id=actor_user.id,
            action_type="seller_adjustment",
            previous_status=settlement.status if settlement is not None else None,
            resulting_status=settlement.status if settlement is not None else None,
            outcome="recorded",
            notes=clean_desc,
            sanitized_metadata={
                "currency": target_currency,
                "adjustment_amount": quant_amount,
                "source_id": source_id,
            },
        )
        db.commit()
        db.refresh(entry)
        return entry, created

    except (SettlementValidationError, SettlementStateError) as exc:
        db.rollback()
        _persist_rejected_settlement_audit_safely(
            db,
            settlement_id=settlement_id,
            business_id=business_id,
            admin_user_id=actor_user.id,
            action_type="seller_adjustment",
            previous_status=None,
            resulting_status=None,
            outcome="rejected",
            error=exc,
            notes=clean_desc,
        )
        raise
    except Exception:
        db.rollback()
        raise


def record_settlement_correction_adjustment(
    db: Session,
    *,
    business_id: UUID,
    amount: Decimal,
    currency: str,
    description: str,
    actor_user: User,
    settlement_id: UUID | None = None,
    seller_order_id: UUID | None = None,
    reference_id: UUID | None = None,
    idempotency_key: str | None = None,
) -> SellerLedgerEntry:
    """Record (or idempotently replay) a corrective seller adjustment and return the ledger entry."""
    entry, _ = record_settlement_correction_adjustment_with_status(
        db,
        business_id=business_id,
        amount=amount,
        currency=currency,
        description=description,
        actor_user=actor_user,
        settlement_id=settlement_id,
        seller_order_id=seller_order_id,
        reference_id=reference_id,
        idempotency_key=idempotency_key,
    )
    return entry


def _validate_date_range(
    created_from: datetime | None,
    created_to: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    norm_from = _normalize_utc(created_from) if created_from is not None else None
    norm_to = _normalize_utc(created_to) if created_to is not None else None
    if norm_from is not None and norm_to is not None and norm_from > norm_to:
        raise SettlementValidationError(
            "created_from must be less than or equal to created_to"
        )
    return norm_from, norm_to


def _validate_sort_order(sort_order: str) -> str:
    norm = (sort_order or "").strip().lower()
    if norm not in {"asc", "desc"}:
        raise SettlementValidationError("sort_order must be 'asc' or 'desc'")
    return norm


def _load_settlement_items_with_entries(
    db: Session,
    *,
    settlement_id: UUID,
) -> list[dict[str, Any]]:
    rows = db.execute(
        select(SellerSettlementItem, SellerLedgerEntry)
        .join(
            SellerLedgerEntry,
            SellerLedgerEntry.id == SellerSettlementItem.ledger_entry_id,
        )
        .where(SellerSettlementItem.settlement_id == settlement_id)
        .order_by(
            SellerLedgerEntry.created_at.asc(),
            SellerLedgerEntry.id.asc(),
        )
    ).all()
    items: list[dict[str, Any]] = []
    for item, entry in rows:
        items.append(
            {
                "id": item.id,
                "ledger_entry_id": item.ledger_entry_id,
                "is_active": item.is_active,
                "released_at": item.released_at,
                "created_at": item.created_at,
                "entry_type": entry.entry_type,
                "amount": Decimal(str(entry.amount)).quantize(
                    MONEY_QUANT, rounding=ROUND_HALF_UP
                ),
                "currency": entry.currency,
                "source_type": entry.source_type,
                "source_id": entry.source_id,
                "seller_order_id": entry.seller_order_id,
                "payment_id": entry.payment_id,
                "refund_id": entry.refund_id,
                "description": entry.description,
                "entry_created_at": entry.created_at,
            }
        )
    return items


def list_settlements_for_admin(
    db: Session,
    *,
    business_id: UUID | None = None,
    status: str | None = None,
    currency: str | None = None,
    settlement_number: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[SellerSettlement], int]:
    """List settlements across sellers for marketplace admins with deterministic pagination."""
    norm_from, norm_to = _validate_date_range(created_from, created_to)
    norm_order = _validate_sort_order(sort_order)

    stmt = select(SellerSettlement)
    if business_id is not None:
        stmt = stmt.where(SellerSettlement.business_id == business_id)
    if status is not None:
        norm_status = status.strip().lower()
        if norm_status not in SETTLEMENT_STATUSES:
            raise SettlementValidationError(
                f"Invalid settlement status filter '{status}'"
            )
        stmt = stmt.where(SellerSettlement.status == norm_status)
    if currency is not None:
        norm_cur = _normalize_currency(currency)
        stmt = stmt.where(SellerSettlement.currency == norm_cur)
    if settlement_number is not None and settlement_number.strip():
        stmt = stmt.where(
            SellerSettlement.settlement_number == settlement_number.strip().upper()
        )
    if norm_from is not None:
        stmt = stmt.where(SellerSettlement.created_at >= norm_from)
    if norm_to is not None:
        stmt = stmt.where(SellerSettlement.created_at <= norm_to)

    sort_columns = {
        "created_at": SellerSettlement.created_at,
        "updated_at": SellerSettlement.updated_at,
        "net_payout_amount": SellerSettlement.net_payout_amount,
        "status": SellerSettlement.status,
        "approved_at": SellerSettlement.approved_at,
        "paid_at": SellerSettlement.paid_at,
    }
    if sort_by not in sort_columns:
        raise SettlementValidationError(f"Unsupported sort_by field '{sort_by}'")

    stmt = apply_sorting(stmt, SellerSettlement, sort_columns, sort_by, norm_order)
    stmt = stmt.order_by(
        SellerSettlement.id.desc() if norm_order == "desc" else SellerSettlement.id.asc()
    )
    return paginate_select(db, stmt, page=page, page_size=page_size)


def get_settlement_detail_for_admin(
    db: Session,
    *,
    settlement_id: UUID,
) -> dict[str, Any]:
    """Return full settlement detail, claimed ledger items, and outbox audit events for admins."""
    settlement = db.get(SellerSettlement, settlement_id)
    if settlement is None:
        raise SettlementNotFoundError("Settlement not found")

    items = _load_settlement_items_with_entries(db, settlement_id=settlement.id)
    audit_events = (
        db.execute(
            select(SettlementAuditOutbox)
            .where(SettlementAuditOutbox.settlement_id == settlement.id)
            .order_by(
                SettlementAuditOutbox.occurred_at.desc(),
                SettlementAuditOutbox.id.desc(),
            )
            .limit(50)
        )
        .scalars()
        .all()
    )
    return {
        "settlement": settlement,
        "items": items,
        "audit_events": audit_events,
    }


def list_settlements_for_seller(
    db: Session,
    *,
    business_id: UUID,
    status: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[SellerSettlement], int]:
    """List read-only settlements strictly scoped to the seller's own business."""
    business = db.get(Business, business_id)
    if business is None:
        raise SettlementNotFoundError("Seller business not found")

    norm_from, norm_to = _validate_date_range(created_from, created_to)
    norm_order = _validate_sort_order(sort_order)

    stmt = select(SellerSettlement).where(SellerSettlement.business_id == business_id)
    if status is not None:
        norm_status = status.strip().lower()
        if norm_status not in SETTLEMENT_STATUSES:
            raise SettlementValidationError(
                f"Invalid settlement status filter '{status}'"
            )
        stmt = stmt.where(SellerSettlement.status == norm_status)
    if norm_from is not None:
        stmt = stmt.where(SellerSettlement.created_at >= norm_from)
    if norm_to is not None:
        stmt = stmt.where(SellerSettlement.created_at <= norm_to)

    sort_columns = {
        "created_at": SellerSettlement.created_at,
        "net_payout_amount": SellerSettlement.net_payout_amount,
        "status": SellerSettlement.status,
        "approved_at": SellerSettlement.approved_at,
        "paid_at": SellerSettlement.paid_at,
    }
    if sort_by not in sort_columns:
        raise SettlementValidationError(f"Unsupported sort_by field '{sort_by}'")

    stmt = apply_sorting(stmt, SellerSettlement, sort_columns, sort_by, norm_order)
    stmt = stmt.order_by(
        SellerSettlement.id.desc() if norm_order == "desc" else SellerSettlement.id.asc()
    )
    return paginate_select(db, stmt, page=page, page_size=page_size)


def get_settlement_detail_for_seller(
    db: Session,
    *,
    business_id: UUID,
    settlement_id: UUID,
) -> dict[str, Any]:
    """Return seller-scoped settlement details without internal admin/audit fields."""
    settlement = db.execute(
        select(SellerSettlement).where(
            SellerSettlement.id == settlement_id,
            SellerSettlement.business_id == business_id,
        )
    ).scalar_one_or_none()
    if settlement is None:
        raise SettlementNotFoundError("Settlement not found")

    items = _load_settlement_items_with_entries(db, settlement_id=settlement.id)
    return {
        "settlement": settlement,
        "items": items,
    }


def list_seller_ledger_for_business(
    db: Session,
    *,
    business_id: UUID,
    currency: str | None = None,
    entry_type: str | None = None,
    seller_order_id: UUID | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """List immutable ledger entries and live currency-isolated balance for a seller business."""
    business = db.get(Business, business_id)
    if business is None:
        raise SettlementNotFoundError("Seller business not found")

    target_currency = _normalize_currency(currency, expected=business.currency)
    norm_from, norm_to = _validate_date_range(created_from, created_to)
    norm_order = _validate_sort_order(sort_order)

    stmt = select(SellerLedgerEntry).where(
        SellerLedgerEntry.business_id == business_id,
        SellerLedgerEntry.currency == target_currency,
    )
    if entry_type is not None:
        norm_type = entry_type.strip().lower()
        if norm_type not in LEDGER_ENTRY_TYPES:
            raise SettlementValidationError(
                f"Invalid ledger entry_type filter '{entry_type}'"
            )
        stmt = stmt.where(SellerLedgerEntry.entry_type == norm_type)
    if seller_order_id is not None:
        stmt = stmt.where(SellerLedgerEntry.seller_order_id == seller_order_id)
    if norm_from is not None:
        stmt = stmt.where(SellerLedgerEntry.created_at >= norm_from)
    if norm_to is not None:
        stmt = stmt.where(SellerLedgerEntry.created_at <= norm_to)

    sort_columns = {
        "created_at": SellerLedgerEntry.created_at,
        "amount": SellerLedgerEntry.amount,
        "entry_type": SellerLedgerEntry.entry_type,
    }
    if sort_by not in sort_columns:
        raise SettlementValidationError(f"Unsupported sort_by field '{sort_by}'")

    stmt = apply_sorting(stmt, SellerLedgerEntry, sort_columns, sort_by, norm_order)
    stmt = stmt.order_by(
        SellerLedgerEntry.id.desc() if norm_order == "desc" else SellerLedgerEntry.id.asc()
    )
    items, total = paginate_select(db, stmt, page=page, page_size=page_size)
    balance = get_seller_balance(
        db, business_id=business_id, currency=target_currency
    )
    return {
        "business_id": business_id,
        "currency": target_currency,
        "balance": balance,
        "items": items,
        "total": total,
    }

from datetime import datetime, timezone
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    func,
    inspect as sa_inspect,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database.base import Base

SETTLEMENT_STATUSES = ("pending", "approved", "paid", "failed")


def normalize_payout_reference(value: str | None) -> str | None:
    """Trim whitespace and normalize confirmed payout references to uppercase."""
    if value is None:
        return None
    normalized = value.strip().upper()
    if not normalized:
        raise ValueError("payout_reference cannot be blank")
    if len(normalized) > 150:
        raise ValueError("payout_reference cannot exceed 150 characters")
    return normalized


class SellerSettlement(Base):
    """
    Admin-controlled payout batch aggregating eligible unsettled seller ledger entries.

    Lifecycle:
      - pending -> approved -> paid (terminal)
      - pending -> failed (terminal)
      - approved -> failed (terminal)

    Financial semantics:
      - Authoritative net_payout_amount MUST equal the sum of all linked SellerLedgerEntry.amount
        values in the batch (must be > 0).
      - Summary breakdown columns (gross_amount, commission_amount, refund_amount,
        adjustment_amount, gateway_fee_amount) are Numeric(12, 2) reporting snapshots computed
        using Decimal arithmetic in the settlement service without ambiguous DB arithmetic checks;
        legacy rows created prior to Phase 5A without strict workflow metadata carry is_legacy=True.
    """

    __tablename__ = "seller_settlements"

    __table_args__ = (
        CheckConstraint(
            "net_payout_amount > 0",
            name="ck_seller_settlement_positive_payout",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'paid', 'failed')",
            name="ck_seller_settlement_status_valid",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_seller_settlement_version_positive",
        ),
        CheckConstraint(
            "length(trim(currency)) = 3 AND currency = upper(currency)",
            name="ck_seller_settlement_currency_iso",
        ),
        CheckConstraint(
            "is_legacy = true "
            "OR ("
            "(status = 'pending' AND approved_at IS NULL AND approved_by_user_id IS NULL "
            "AND paid_at IS NULL AND paid_by_user_id IS NULL AND payout_reference IS NULL "
            "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
            "OR (status = 'approved' AND approved_at IS NOT NULL "
            "AND paid_at IS NULL AND paid_by_user_id IS NULL AND payout_reference IS NULL "
            "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
            "OR (status = 'paid' AND approved_at IS NOT NULL AND paid_at IS NOT NULL "
            "AND payout_method IS NOT NULL AND length(trim(payout_method)) > 0 "
            "AND payout_reference IS NOT NULL AND length(trim(payout_reference)) > 0 "
            "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
            "OR (status = 'failed' AND failed_at IS NOT NULL "
            "AND failure_reason IS NOT NULL AND length(trim(failure_reason)) > 0 "
            "AND paid_at IS NULL AND paid_by_user_id IS NULL)"
            ")",
            name="ck_seller_settlement_status_metadata_consistent",
        ),
        Index(
            "ix_seller_settlements_business_status_created",
            "business_id",
            "status",
            "created_at",
        ),
        Index(
            "uq_seller_settlements_business_idempotency_key",
            "business_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_seller_settlements_confirmed_payout_reference",
            func.upper(func.trim(text("payout_reference"))),
            unique=True,
            postgresql_where=text(
                "status = 'paid' AND payout_reference IS NOT NULL AND length(trim(payout_reference)) > 0"
            ),
            sqlite_where=text(
                "status = 'paid' AND payout_reference IS NOT NULL AND length(trim(payout_reference)) > 0"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    business_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("businesses.id", ondelete="RESTRICT"),
        nullable=False,
    )

    settlement_number: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        nullable=False,
    )

    idempotency_key: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
    )

    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )

    gross_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )

    commission_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )

    refund_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )

    adjustment_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )

    gateway_fee_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )

    net_payout_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
        server_default="pending",
    )

    payout_method: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    payout_reference: Mapped[str | None] = mapped_column(
        String(150),
        nullable=True,
    )

    notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    paid_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    failed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    failed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    failure_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )

    is_legacy: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    items = relationship(
        "SellerSettlementItem",
        back_populates="settlement",
        passive_deletes="all",
    )

    @validates("currency")
    def _validate_currency(self, key: str, value: str) -> str:
        norm = (value or "").strip().upper()
        if len(norm) != 3:
            raise ValueError("currency must be a 3-letter ISO code")
        return norm

    @validates("payout_reference")
    def _validate_payout_reference(self, key: str, value: str | None) -> str | None:
        return normalize_payout_reference(value)


class SellerSettlementItem(Base):
    """
    Links an individual SellerLedgerEntry to a SellerSettlement batch.

    Only active items (is_active=True) reserve/lock a ledger_entry_id via partial unique index;
    failed settlement failure transitions set is_active=False and released_at while preserving history.
    """

    __tablename__ = "seller_settlement_items"

    __table_args__ = (
        CheckConstraint(
            "(is_active = true AND released_at IS NULL) "
            "OR (is_active = false AND released_at IS NOT NULL)",
            name="ck_seller_settlement_item_release_state",
        ),
        UniqueConstraint(
            "settlement_id",
            "ledger_entry_id",
            name="uq_seller_settlement_items_settlement_entry",
        ),
        Index(
            "uq_seller_settlement_items_active_ledger_entry",
            "ledger_entry_id",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
        Index("ix_seller_settlement_items_settlement_id", "settlement_id"),
        Index(
            "ix_seller_settlement_items_settlement_active",
            "settlement_id",
            "is_active",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    settlement_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_settlements.id", ondelete="RESTRICT"),
        nullable=False,
    )

    ledger_entry_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("seller_ledger_entries.id", ondelete="RESTRICT"),
        nullable=False,
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    settlement = relationship("SellerSettlement", back_populates="items")
    ledger_entry = relationship("SellerLedgerEntry")


@event.listens_for(SellerSettlement, "before_delete")
def _prevent_settlement_delete(mapper, connection, target) -> None:
    raise ValueError("SellerSettlement is historical and cannot be deleted")


def _values_differ(current_val, persisted_val) -> bool:
    if isinstance(current_val, datetime) and isinstance(persisted_val, datetime):
        cur_utc = (
            current_val.replace(tzinfo=timezone.utc)
            if current_val.tzinfo is None
            else current_val.astimezone(timezone.utc)
        )
        per_utc = (
            persisted_val.replace(tzinfo=timezone.utc)
            if persisted_val.tzinfo is None
            else persisted_val.astimezone(timezone.utc)
        )
        return cur_utc != per_utc
    return current_val != persisted_val


@event.listens_for(SellerSettlement, "before_update")
def _prevent_terminal_settlement_mutation(mapper, connection, target) -> None:
    db_row = (
        connection.execute(
            SellerSettlement.__table__.select().where(
                SellerSettlement.__table__.c.id == target.id
            )
        )
        .mappings()
        .one_or_none()
    )
    if db_row is None:
        return

    previous_status = db_row["status"]

    for immutable_attr in ("business_id", "settlement_number", "currency", "is_legacy"):
        if _values_differ(getattr(target, immutable_attr), db_row[immutable_attr]):
            raise ValueError(
                f"SellerSettlement immutable identity field '{immutable_attr}' cannot be modified"
            )

    if previous_status in {"paid", "failed"}:
        raise ValueError(
            f"SellerSettlement in terminal status '{previous_status}' is immutable and cannot be modified"
        )
    allowed_transitions = {
        "pending": {"pending", "approved", "failed"},
        "approved": {"approved", "paid", "failed"},
    }
    if target.status not in allowed_transitions.get(previous_status, set()):
        raise ValueError(
            f"Invalid settlement status transition from '{previous_status}' to '{target.status}'"
        )

    if previous_status == "approved":
        for locked_attr in (
            "gross_amount",
            "commission_amount",
            "refund_amount",
            "adjustment_amount",
            "gateway_fee_amount",
            "net_payout_amount",
            "approved_at",
            "approved_by_user_id",
        ):
            if _values_differ(getattr(target, locked_attr), db_row[locked_attr]):
                raise ValueError(
                    f"Approved SellerSettlement field '{locked_attr}' cannot be modified"
                )


@event.listens_for(SellerSettlementItem, "before_delete")
def _prevent_settlement_item_delete(mapper, connection, target) -> None:
    raise ValueError("SellerSettlementItem is historical and cannot be deleted")


@event.listens_for(SellerSettlementItem, "before_update")
def _prevent_invalid_settlement_item_update(mapper, connection, target) -> None:
    state = sa_inspect(target)
    for immutable_attr in ("settlement_id", "ledger_entry_id"):
        if state.attrs[immutable_attr].history.has_changes():
            raise ValueError(
                f"SellerSettlementItem foreign key '{immutable_attr}' cannot be reassigned"
            )

    active_hist = state.attrs.is_active.history
    was_active = active_hist.deleted[0] if active_hist.deleted else target.is_active
    if not was_active:
        raise ValueError(
            "Released SellerSettlementItem is historical and cannot be modified or reactivated"
        )
    if target.is_active:
        raise ValueError(
            "Active SellerSettlementItem cannot be modified except to release upon parent failure"
        )
    if target.released_at is None:
        raise ValueError(
            "Releasing SellerSettlementItem requires released_at timestamp"
        )
    parent_status = connection.execute(
        SellerSettlement.__table__.select()
        .with_only_columns(SellerSettlement.__table__.c.status)
        .where(SellerSettlement.__table__.c.id == target.settlement_id)
    ).scalar_one_or_none()
    if parent_status != "failed":
        raise ValueError(
            "SellerSettlementItem can only be released when parent settlement has transitioned to failed"
        )

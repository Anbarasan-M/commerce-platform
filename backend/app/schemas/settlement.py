from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
)

from app.schemas.pagination import PaginatedResponse


def _ensure_utc_datetime(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


UtcDateTime = Annotated[datetime, BeforeValidator(_ensure_utc_datetime)]


def _strip_required_str(value: Any, *, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} cannot exceed {max_len} characters")
    return cleaned


def _strip_optional_str(value: Any, *, field_name: str, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} cannot exceed {max_len} characters")
    return cleaned


def _normalize_iso_currency(value: str) -> str:
    cleaned = value.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise ValueError("currency must be a 3-letter ISO code")
    return cleaned


# ---------------------------------------------------------------------------
# Admin Request Schemas
# ---------------------------------------------------------------------------


class AdminSettlementPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    business_id: UUID
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    ledger_entry_ids: list[UUID] | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_iso_currency(v)


class AdminSettlementCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    business_id: UUID
    idempotency_key: str = Field(..., min_length=1, max_length=120)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    ledger_entry_ids: list[UUID] | None = None
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str) -> str:
        return _strip_required_str(v, field_name="idempotency_key", max_len=120)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_iso_currency(v)

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="notes", max_len=2000)

    @field_validator("ledger_entry_ids")
    @classmethod
    def validate_ledger_entry_ids(cls, v: list[UUID] | None) -> list[UUID] | None:
        if v is None:
            return None
        if len(v) == 0:
            raise ValueError("ledger_entry_ids cannot be empty when provided")
        if len(set(v)) != len(v):
            raise ValueError("Duplicate ledger_entry_ids are not allowed")
        return v


class AdminSettlementApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="idempotency_key", max_len=120)

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="notes", max_len=2000)


class AdminSettlementFailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=2000)
    expected_version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, max_length=120)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        return _strip_required_str(v, field_name="reason", max_len=2000)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="idempotency_key", max_len=120)


class AdminSettlementPayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payout_method: str = Field(..., min_length=1, max_length=50)
    payout_reference: str = Field(..., min_length=1, max_length=150)
    paid_at: UtcDateTime | None = None
    expected_version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("payout_method")
    @classmethod
    def validate_payout_method(cls, v: str) -> str:
        return _strip_required_str(v, field_name="payout_method", max_len=50)

    @field_validator("payout_reference")
    @classmethod
    def validate_payout_reference(cls, v: str) -> str:
        return _strip_required_str(v, field_name="payout_reference", max_len=150)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="idempotency_key", max_len=120)

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="notes", max_len=2000)


class AdminSettlementReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=2000)
    confirm_reversal: bool = Field(
        ...,
        description="Explicit confirmation required to post a compensating reversal entry",
    )
    idempotency_key: str | None = Field(default=None, max_length=120)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        return _strip_required_str(v, field_name="reason", max_len=2000)

    @field_validator("confirm_reversal")
    @classmethod
    def validate_confirm_reversal(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("confirm_reversal must be true to execute settlement reversal")
        return v

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="idempotency_key", max_len=120)


class AdminSellerAdjustmentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal
    currency: str = Field(..., min_length=3, max_length=3)
    description: str = Field(..., min_length=1, max_length=500)
    confirm_adjustment: bool = Field(
        ...,
        description="Explicit confirmation required to post a manual seller ledger adjustment",
    )
    settlement_id: UUID | None = None
    seller_order_id: UUID | None = None
    reference_id: UUID | None = None
    idempotency_key: str | None = Field(default=None, max_length=120)

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("amount must be a finite decimal value")
        if v == Decimal("0"):
            raise ValueError("amount cannot be zero")
        if v.as_tuple().exponent < -2:
            raise ValueError("amount cannot have more than 2 decimal places")
        return v.quantize(Decimal("0.01"))

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        return _normalize_iso_currency(v)

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        return _strip_required_str(v, field_name="description", max_len=500)

    @field_validator("confirm_adjustment")
    @classmethod
    def validate_confirm_adjustment(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("confirm_adjustment must be true to record seller adjustment")
        return v

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: str | None) -> str | None:
        return _strip_optional_str(v, field_name="idempotency_key", max_len=120)


# ---------------------------------------------------------------------------
# Admin Response Schemas
# ---------------------------------------------------------------------------


class AdminSettlementSummaryBreakdown(BaseModel):
    gross_amount: Decimal
    commission_amount: Decimal
    refund_amount: Decimal
    adjustment_amount: Decimal
    gateway_fee_amount: Decimal
    net_payout_amount: Decimal


class AdminPreviewEligibleEntryResponse(BaseModel):
    id: UUID
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    seller_order_id: UUID | None = None
    payment_id: UUID | None = None
    refund_id: UUID | None = None
    description: str | None = None
    created_at: UtcDateTime


class AdminPreviewIneligibleEntryResponse(BaseModel):
    id: UUID
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    reasons: list[str]
    reason: str
    blocking_settlement_id: UUID | None = None
    blocking_settlement_status: str | None = None
    created_at: UtcDateTime


class AdminSettlementPreviewResponse(BaseModel):
    business_id: UUID
    currency: str
    total_ledger_balance: Decimal
    available_unsettled_balance: Decimal
    existing_pending_settlement_balance: Decimal
    existing_approved_settlement_balance: Decimal
    pending_settlement_balance: Decimal
    previously_paid_payout_total: Decimal
    proposed_settlement_amount: Decimal | None = None
    selected_net_amount: Decimal
    can_settle: bool
    ineligibility_reason: str | None = None
    summary: AdminSettlementSummaryBreakdown
    eligible_ledger_entries: list[AdminPreviewEligibleEntryResponse]
    ineligible_ledger_entries: list[AdminPreviewIneligibleEntryResponse]


class AdminSettlementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    settlement_number: str
    idempotency_key: str | None = None
    currency: str
    gross_amount: Decimal
    commission_amount: Decimal
    refund_amount: Decimal
    adjustment_amount: Decimal
    gateway_fee_amount: Decimal
    net_payout_amount: Decimal
    status: str
    payout_method: str | None = None
    payout_reference: str | None = None
    notes: str | None = None
    created_by_user_id: UUID | None = None
    approved_by_user_id: UUID | None = None
    approved_at: UtcDateTime | None = None
    paid_by_user_id: UUID | None = None
    paid_at: UtcDateTime | None = None
    failed_by_user_id: UUID | None = None
    failed_at: UtcDateTime | None = None
    failure_reason: str | None = None
    version: int
    is_legacy: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime


class AdminSettlementItemResponse(BaseModel):
    id: UUID
    ledger_entry_id: UUID
    is_active: bool
    released_at: UtcDateTime | None = None
    created_at: UtcDateTime
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    seller_order_id: UUID | None = None
    payment_id: UUID | None = None
    refund_id: UUID | None = None
    description: str | None = None
    entry_created_at: UtcDateTime


class AdminSettlementAuditEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    idempotency_key: str
    settlement_id: UUID | None = None
    business_id: UUID
    ledger_entry_id: UUID | None = None
    admin_user_id: UUID | None = None
    action_type: str
    previous_status: str | None = None
    resulting_status: str | None = None
    outcome: str
    error_classification: str | None = None
    notes: str | None = None
    sanitized_metadata: dict[str, Any] | None = None
    status: str
    attempt_count: int
    occurred_at: UtcDateTime
    delivered_at: UtcDateTime | None = None
    next_retry_at: UtcDateTime | None = None
    last_error: str | None = None
    created_at: UtcDateTime


class AdminSettlementDetailResponse(BaseModel):
    settlement: AdminSettlementResponse
    items: list[AdminSettlementItemResponse]
    audit_events: list[AdminSettlementAuditEventResponse]


class AdminSettlementListResponse(PaginatedResponse[AdminSettlementResponse]):
    pass


class AdminLedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    seller_order_id: UUID | None = None
    payment_id: UUID | None = None
    refund_id: UUID | None = None
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    description: str | None = None
    created_by_user_id: UUID | None = None
    created_at: UtcDateTime


# ---------------------------------------------------------------------------
# Seller Read-Only Privacy-Filtered Response Schemas
# ---------------------------------------------------------------------------


class SellerSettlementResponse(BaseModel):
    """Seller-safe settlement view omitting internal admin notes, actor IDs, and failure reasons."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    settlement_number: str
    currency: str
    gross_amount: Decimal
    commission_amount: Decimal
    refund_amount: Decimal
    adjustment_amount: Decimal
    gateway_fee_amount: Decimal
    net_payout_amount: Decimal
    status: str
    payout_method: str | None = None
    payout_reference: str | None = None
    approved_at: UtcDateTime | None = None
    paid_at: UtcDateTime | None = None
    failed_at: UtcDateTime | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class SellerSettlementItemResponse(BaseModel):
    id: UUID
    ledger_entry_id: UUID
    is_active: bool
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    seller_order_id: UUID | None = None
    description: str | None = None
    entry_created_at: UtcDateTime


class SellerSettlementDetailResponse(BaseModel):
    settlement: SellerSettlementResponse
    items: list[SellerSettlementItemResponse]


class SellerSettlementListResponse(PaginatedResponse[SellerSettlementResponse]):
    pass


class SellerLedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    seller_order_id: UUID | None = None
    entry_type: str
    amount: Decimal
    currency: str
    source_type: str
    source_id: UUID
    description: str | None = None
    created_at: UtcDateTime


class SellerBalanceSummaryResponse(BaseModel):
    business_id: UUID
    currency: str
    total_balance: Decimal
    available_unsettled_balance: Decimal
    pending_settlement_balance: Decimal
    settled_payout_total: Decimal


class SellerLedgerListResponse(PaginatedResponse[SellerLedgerEntryResponse]):
    balance: SellerBalanceSummaryResponse

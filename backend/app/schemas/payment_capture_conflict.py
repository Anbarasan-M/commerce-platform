from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.pagination import PaginatedResponse
from app.schemas.refund import RefundResponse

ConflictStatus = Literal["open", "recovered", "refunded"]
ConflictDetectionSource = Literal["webhook", "reconciliation", "verification"]


class SanitizedGatewayMetadata(BaseModel):
    """Allowlisted non-sensitive payment capture metadata safe for admin visibility."""

    id: str | None = Field(default=None, max_length=255)
    entity: str | None = Field(default=None, max_length=50)
    amount: int | None = None
    currency: str | None = Field(default=None, max_length=10)
    status: str | None = Field(default=None, max_length=30)
    order_id: str | None = Field(default=None, max_length=255)
    method: str | None = Field(default=None, max_length=50)
    captured: bool | None = None
    fee: int | None = None
    tax: int | None = None
    amount_refunded: int | None = None
    refund_status: str | None = Field(default=None, max_length=30)
    acquirer_data: dict[str, Any] | None = None
    error_code: str | None = Field(default=None, max_length=100)
    error_description: str | None = Field(default=None, max_length=500)
    error_reason: str | None = Field(default=None, max_length=255)
    created_at: int | None = None


class ConflictReconciliationLogItem(BaseModel):
    """Sanitized audit/reconciliation history entry associated with a capture conflict."""

    id: UUID
    entity_type: str = Field(..., max_length=30)
    entity_id: UUID
    provider: str = Field(..., max_length=50)
    local_status_before: str | None = Field(default=None, max_length=30)
    gateway_status: str | None = Field(default=None, max_length=30)
    local_status_after: str | None = Field(default=None, max_length=30)
    outcome: str = Field(..., max_length=50)
    summary: str | None = Field(default=None, max_length=500)
    created_at: datetime


class ConflictPaymentSummary(BaseModel):
    id: UUID
    payment_number: str = Field(..., max_length=50)
    status: str = Field(..., max_length=30)
    provider: str = Field(..., max_length=50)
    provider_order_id: str | None = Field(default=None, max_length=255)
    original_provider_payment_id: str | None = Field(default=None, max_length=255)
    amount: Decimal
    currency: str = Field(..., max_length=3)
    created_at: datetime
    updated_at: datetime


class ConflictOrderSummary(BaseModel):
    id: UUID
    order_number: str = Field(..., max_length=50)
    status: str = Field(..., max_length=30)
    payment_status: str = Field(..., max_length=30)
    refund_status: str = Field(..., max_length=30)
    total_amount: Decimal
    currency: str = Field(..., max_length=3)
    created_at: datetime


class ConflictSellerOrderSummary(BaseModel):
    id: UUID
    seller_order_number: str = Field(..., max_length=50)
    business_id: UUID
    store_id: UUID
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal
    total_amount: Decimal
    currency: str = Field(..., max_length=3)
    status: str = Field(..., max_length=30)
    refund_status: str = Field(..., max_length=30)


class ConflictResolutionInfo(BaseModel):
    """Informational eligibility assessment plus current resolution & audit history."""

    recovery_eligible: bool
    recovery_ineligibility_reasons: list[str]
    refund_eligible: bool
    refund_ineligibility_reasons: list[str]
    eligibility_is_informational: bool = True
    recovery_refund: RefundResponse | None = None
    reconciliation_history: list[ConflictReconciliationLogItem]


class PaymentCaptureConflictSummaryResponse(BaseModel):
    id: UUID
    payment_id: UUID
    payment_number: str = Field(..., max_length=50)
    payment_status: str = Field(..., max_length=30)
    order_id: UUID
    order_number: str = Field(..., max_length=50)
    order_status: str = Field(..., max_length=30)
    order_payment_status: str = Field(..., max_length=30)
    provider: str = Field(..., max_length=50)
    provider_order_id: str | None = Field(default=None, max_length=255)
    gateway_payment_id: str = Field(..., max_length=255)
    captured_amount: Decimal
    currency: str = Field(..., max_length=3)
    detected_via: ConflictDetectionSource
    status: ConflictStatus
    resolved_by_user_id: UUID | None = None
    recovery_refund_id: UUID | None = None
    resolution_notes: str | None = Field(default=None, max_length=1000)
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    gateway_metadata: SanitizedGatewayMetadata | None = None

    model_config = ConfigDict(from_attributes=True)


class PaymentCaptureConflictListResponse(
    PaginatedResponse[PaymentCaptureConflictSummaryResponse]
):
    pass


class PaymentCaptureConflictDetailResponse(BaseModel):
    id: UUID
    status: ConflictStatus
    provider: str = Field(..., max_length=50)
    provider_order_id: str | None = Field(default=None, max_length=255)
    gateway_payment_id: str = Field(..., max_length=255)
    captured_amount: Decimal
    currency: str = Field(..., max_length=3)
    detected_via: ConflictDetectionSource
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None
    resolved_by_user_id: UUID | None = None
    resolution_notes: str | None = Field(default=None, max_length=1000)
    recovery_refund_id: UUID | None = None
    gateway_metadata: SanitizedGatewayMetadata | None = None
    payment: ConflictPaymentSummary
    order: ConflictOrderSummary
    seller_orders: list[ConflictSellerOrderSummary]
    resolution: ConflictResolutionInfo


class AdminConflictRecoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution_notes: str = Field(..., min_length=1, max_length=1000)

    @field_validator("resolution_notes")
    @classmethod
    def _strip_and_require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("resolution_notes must not be empty")
        return cleaned


class AdminConflictRefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    resolution_notes: str = Field(..., min_length=1, max_length=1000)

    @field_validator("resolution_notes")
    @classmethod
    def _strip_and_require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("resolution_notes must not be empty")
        return cleaned


class AdminConflictRecoverResponse(BaseModel):
    result: str = Field(..., max_length=50)
    already_recovered: bool
    conflict_id: UUID
    conflict_status: ConflictStatus
    payment_id: UUID
    order_id: UUID
    payment_status: str = Field(..., max_length=30)
    order_status: str = Field(..., max_length=30)
    order_payment_status: str = Field(..., max_length=30)
    gateway_payment_id: str = Field(..., max_length=255)
    resolved_by_user_id: UUID | None = None
    resolved_at: datetime | None = None
    resolution_notes: str | None = Field(default=None, max_length=1000)
    reactivated_reservations: int
    ledger_entries_posted: int


class AdminConflictRefundResponse(BaseModel):
    refund_id: UUID
    conflict_id: UUID
    payment_id: UUID
    order_id: UUID
    refund_number: str = Field(..., max_length=50)
    provider: str = Field(..., max_length=50)
    provider_payment_id: str | None = Field(default=None, max_length=255)
    provider_refund_id: str | None = Field(default=None, max_length=100)
    amount: Decimal
    currency: str = Field(..., max_length=3)
    refund_status: str = Field(..., max_length=30)
    conflict_status: ConflictStatus
    resolution_state: ConflictStatus
    resolution_notes: str | None = Field(default=None, max_length=1000)
    resolved_by_user_id: UUID | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

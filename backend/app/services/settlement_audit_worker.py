from __future__ import annotations

from datetime import datetime, timedelta, timezone
import argparse
import json
import logging
import re
import signal
import threading
from typing import Any, Callable, Sequence
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import configure_logging, correlation_scope
from app.core.metrics import Counter, Histogram, worker_execution_failures_total
from app.database.database import SessionLocal
from app.models.reconciliation_log import ReconciliationLog
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.services.health_service import record_worker_heartbeat
from app.services.job_monitoring_service import (
    finish_job_run,
    record_worker_poll_heartbeat,
    start_job_run,
)
from app.services.reconciliation_log_service import create_reconciliation_log

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 50
DEFAULT_LOCK_TTL_SECONDS = 120
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_BACKOFF_SECONDS = 60
DEFAULT_MAX_BACKOFF_SECONDS = 3600

SETTLEMENT_AUDIT_PROVIDER = "settlement_audit"

_SENSITIVE_KEY_TOKENS = (
    "secret",
    "token",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "key_secret",
    "signature",
    "credential",
    "pan",
    "aadhaar",
    "bank_account",
    "account_number",
    "ifsc",
    "upi",
)

_TEXT_SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(
        r"(?i)\b(secret|token|password|api_key|key_secret|signature|authorization|ifsc|account_number)\s*[:=]\s*[^\s,;\"']+"
    ),
)

settlement_audit_deliveries_total = Counter(
    "settlement_audit_outbox_deliveries_total",
    "Total settlement audit outbox events processed cleanly",
    label_names=("status",),
)

settlement_audit_failures_total = Counter(
    "settlement_audit_outbox_failures_total",
    "Total settlement audit outbox delivery failures",
    label_names=("stage",),
)

settlement_audit_batch_duration_seconds = Histogram(
    "settlement_audit_worker_batch_duration_seconds",
    "Duration of settlement audit worker batch processing cycles",
)


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_audit_text(text: str | None, *, max_len: int = 500) -> str | None:
    """Redact credential/token fragments from human-readable audit notes or errors."""
    if text is None:
        return None
    cleaned = str(text).strip()
    if not cleaned:
        return None
    for pattern in _TEXT_SECRET_PATTERNS:
        cleaned = pattern.sub(
            lambda m: (
                f"{m.group(1)}=[REDACTED]"
                if m.lastindex and m.group(1)
                else "Bearer [REDACTED]"
            ),
            cleaned,
        )
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def sanitize_audit_payload(payload: Any) -> Any:
    """Recursively redact sensitive keys/values from metadata before durable delivery."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        sanitized: dict[str, Any] = {}
        for raw_key, raw_val in payload.items():
            key_str = str(raw_key)
            key_lower = key_str.strip().lower()
            if any(tok in key_lower for tok in _SENSITIVE_KEY_TOKENS):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = sanitize_audit_payload(raw_val)
        return sanitized
    if isinstance(payload, (list, tuple)):
        return [sanitize_audit_payload(item) for item in payload]
    if isinstance(payload, str):
        return sanitize_audit_text(payload, max_len=500)
    if isinstance(payload, (int, float, bool)):
        return payload
    return str(payload)


def calculate_settlement_audit_retry_delay(
    attempt_number: int,
    *,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
) -> int:
    """Compute bounded exponential backoff delay (seconds) for failed audit delivery retries."""
    exponent = max(0, int(attempt_number) - 1)
    delay = max(1, int(base_backoff_seconds)) * (2**exponent)
    return min(max(1, int(max_backoff_seconds)), delay)


def recover_expired_settlement_audit_leases(
    db: Session,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> dict[str, int]:
    """
    Recover abandoned 'processing' SettlementAuditOutbox rows whose worker leases expired.

    Rows below max_attempts return to 'pending' for retry; rows at/above max_attempts move
    to terminal 'failed' state so stuck worker crashes never silently drop or hang audits.
    """
    now = datetime.now(timezone.utc)

    fail_res = db.execute(
        update(SettlementAuditOutbox)
        .where(
            SettlementAuditOutbox.status == "processing",
            SettlementAuditOutbox.delivered_at.is_(None),
            SettlementAuditOutbox.locked_until.is_not(None),
            SettlementAuditOutbox.locked_until < now,
            (SettlementAuditOutbox.attempt_count + 1) >= max_attempts,
        )
        .values(
            status="failed",
            attempt_count=SettlementAuditOutbox.attempt_count + 1,
            locked_until=None,
            lease_token=None,
            next_retry_at=None,
            last_error=func.coalesce(
                SettlementAuditOutbox.last_error,
                "Worker lease expired at max attempts",
            ),
        )
    )
    requeue_res = db.execute(
        update(SettlementAuditOutbox)
        .where(
            SettlementAuditOutbox.status == "processing",
            SettlementAuditOutbox.delivered_at.is_(None),
            SettlementAuditOutbox.locked_until.is_not(None),
            SettlementAuditOutbox.locked_until < now,
            (SettlementAuditOutbox.attempt_count + 1) < max_attempts,
        )
        .values(
            status="pending",
            attempt_count=SettlementAuditOutbox.attempt_count + 1,
            locked_until=None,
            lease_token=None,
            next_retry_at=now,
            last_error=func.coalesce(
                SettlementAuditOutbox.last_error,
                "Worker lease expired prior to completion; requeued",
            ),
        )
    )

    requeued = int(requeue_res.rowcount or 0)
    failed = int(fail_res.rowcount or 0)
    if requeued > 0 or failed > 0:
        db.commit()
        logger.warning(
            "Recovered expired settlement audit outbox leases",
            extra={"requeued": requeued, "failed": failed},
        )
    return {"requeued": requeued, "failed": failed}


def renew_settlement_audit_lease(
    db: Session,
    outbox_id: UUID,
    *,
    lock_ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    lease_token: str,
) -> datetime | None:
    """Extend lease expiration while the worker still holds ownership of a processing outbox row."""
    now = datetime.now(timezone.utc)
    new_locked_until = now + timedelta(seconds=max(1, int(lock_ttl_seconds)))
    res = db.execute(
        update(SettlementAuditOutbox)
        .where(
            SettlementAuditOutbox.id == outbox_id,
            SettlementAuditOutbox.status == "processing",
            SettlementAuditOutbox.lease_token == lease_token,
        )
        .values(locked_until=new_locked_until)
    )
    if int(res.rowcount or 0) != 1:
        db.rollback()
        return None
    db.commit()
    return new_locked_until


def _start_audit_lease_heartbeat(
    outbox_id: UUID,
    *,
    lock_ttl_seconds: int,
    renew_interval_seconds: float,
    session_factory: Callable[[], Session],
    lease_token: str,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()

    def _run() -> None:
        while not stop_event.wait(renew_interval_seconds):
            hb_db = session_factory()
            try:
                renewed = renew_settlement_audit_lease(
                    hb_db,
                    outbox_id,
                    lock_ttl_seconds=lock_ttl_seconds,
                    lease_token=lease_token,
                )
                if renewed is None:
                    break
            except Exception:
                logger.exception(
                    "Settlement audit lease heartbeat error",
                    extra={"outbox_id": str(outbox_id)},
                )
                hb_db.rollback()
            finally:
                hb_db.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return stop_event, thread


def _claim_due_outbox_ids(
    db: Session,
    *,
    batch_size: int,
    max_attempts: int,
    lock_ttl_seconds: int,
    lease_token: str,
) -> list[UUID]:
    now = datetime.now(timezone.utc)
    due_ids = list(
        db.execute(
            select(SettlementAuditOutbox.id)
            .where(
                SettlementAuditOutbox.status == "pending",
                SettlementAuditOutbox.delivered_at.is_(None),
                SettlementAuditOutbox.attempt_count < max_attempts,
                or_(
                    SettlementAuditOutbox.next_retry_at.is_(None),
                    SettlementAuditOutbox.next_retry_at <= now,
                ),
                or_(
                    SettlementAuditOutbox.locked_until.is_(None),
                    SettlementAuditOutbox.locked_until < now,
                ),
            )
            .order_by(
                SettlementAuditOutbox.created_at.asc(),
                SettlementAuditOutbox.occurred_at.asc(),
                SettlementAuditOutbox.id.asc(),
            )
            .limit(max(1, int(batch_size)))
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    if not due_ids:
        db.commit()
        return []

    locked_until = now + timedelta(seconds=max(1, int(lock_ttl_seconds)))
    db.execute(
        update(SettlementAuditOutbox)
        .where(
            SettlementAuditOutbox.id.in_(due_ids),
            SettlementAuditOutbox.status == "pending",
            SettlementAuditOutbox.delivered_at.is_(None),
        )
        .values(
            status="processing",
            locked_until=locked_until,
            lease_token=lease_token,
        )
    )
    db.commit()

    # Return only rows actually claimed under this worker's lease_token, preserving chronological order.
    claimed_rows = set(
        db.execute(
            select(SettlementAuditOutbox.id).where(
                SettlementAuditOutbox.id.in_(due_ids),
                SettlementAuditOutbox.status == "processing",
                SettlementAuditOutbox.lease_token == lease_token,
            )
        )
        .scalars()
        .all()
    )
    return [oid for oid in due_ids if oid in claimed_rows]


def _build_sanitized_audit_payload(outbox: SettlementAuditOutbox) -> dict[str, Any]:
    return {
        "outbox_id": str(outbox.id),
        "idempotency_key": outbox.idempotency_key,
        "settlement_id": str(outbox.settlement_id) if outbox.settlement_id else None,
        "business_id": str(outbox.business_id),
        "ledger_entry_id": str(outbox.ledger_entry_id) if outbox.ledger_entry_id else None,
        "admin_user_id": str(outbox.admin_user_id) if outbox.admin_user_id else None,
        "action_type": outbox.action_type,
        "previous_status": outbox.previous_status,
        "resulting_status": outbox.resulting_status,
        "outcome": outbox.outcome,
        "error_classification": sanitize_audit_text(
            outbox.error_classification, max_len=100
        ),
        "notes": sanitize_audit_text(outbox.notes, max_len=500),
        "sanitized_metadata": sanitize_audit_payload(outbox.sanitized_metadata),
        "occurred_at": _normalize_utc(outbox.occurred_at).isoformat(),
    }


def _deliver_outbox_in_session(
    db: Session,
    outbox: SettlementAuditOutbox,
    *,
    delivery_sink: Callable[[SettlementAuditOutbox, dict[str, Any]], None] | None = None,
) -> bool:
    """
    Deliver a single sanitized SettlementAuditOutbox event idempotently to ReconciliationLog
    (and optional downstream sink). Never mutates SellerSettlement or SellerLedgerEntry rows.

    Returns True when a new audit log entry was persisted; False when idempotently deduplicated.
    """
    entity_type = (
        "settlement"
        if outbox.settlement_id is not None
        else ("settlement_ledger" if outbox.ledger_entry_id is not None else "business_settlement")
    )
    entity_id = outbox.settlement_id or outbox.ledger_entry_id or outbox.business_id
    audit_marker = f"audit_key=[{outbox.idempotency_key}]"

    existing_log = db.execute(
        select(ReconciliationLog.id).where(
            ReconciliationLog.provider == SETTLEMENT_AUDIT_PROVIDER,
            ReconciliationLog.entity_type == entity_type,
            ReconciliationLog.entity_id == entity_id,
            ReconciliationLog.error_message.contains(audit_marker),
        )
    ).scalar_one_or_none()

    sanitized_payload = _build_sanitized_audit_payload(outbox)
    if existing_log is not None:
        return False

    if delivery_sink is not None:
        delivery_sink(outbox, sanitized_payload)

    summary_json = json.dumps(
        {
            "action_type": sanitized_payload["action_type"],
            "outcome": sanitized_payload["outcome"],
            "error_classification": sanitized_payload["error_classification"],
            "notes": sanitized_payload["notes"],
            "metadata": sanitized_payload["sanitized_metadata"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    summary_text = f"{summary_json[:1500]} | {audit_marker}"

    create_reconciliation_log(
        db=db,
        entity_type=entity_type,
        entity_id=entity_id,
        provider=SETTLEMENT_AUDIT_PROVIDER,
        previous_status=outbox.previous_status[:30] if outbox.previous_status else None,
        gateway_status=outbox.action_type[:30],
        resulting_status=outbox.resulting_status[:30] if outbox.resulting_status else None,
        result=f"audit_{outbox.outcome}"[:50],
        error=summary_text,
        created_at=_normalize_utc(outbox.occurred_at),
    )
    db.flush()
    return True


def process_pending_settlement_audit_outbox(
    db: Session,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    lock_ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
    lease_renew_interval_seconds: float | None = 30.0,
    session_factory: Callable[[], Session] | None = None,
    worker_id: str | None = None,
    delivery_sink: Callable[[SettlementAuditOutbox, dict[str, Any]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """
    Recover expired leases, claim due SettlementAuditOutbox rows chronologically using
    FOR UPDATE SKIP LOCKED, and deliver sanitized immutable audit logs without ever
    mutating financial settlement or ledger rows.
    """
    batch_start = datetime.now(timezone.utc)
    lease_token = uuid4().hex
    resolved_worker_id = worker_id or f"settlement-audit-{lease_token[:8]}"

    counts: dict[str, int] = {
        "recovered_requeued": 0,
        "recovered_failed": 0,
        "claimed": 0,
        "delivered": 0,
        "deduplicated": 0,
        "retried": 0,
        "failed": 0,
    }

    run_id, run_started_at = start_job_run(
        db,
        job_name="settlement_audit_worker",
        worker_id=resolved_worker_id,
    )

    recovered = recover_expired_settlement_audit_leases(db, max_attempts=max_attempts)
    counts["recovered_requeued"] = recovered["requeued"]
    counts["recovered_failed"] = recovered["failed"]

    due_ids = _claim_due_outbox_ids(
        db,
        batch_size=batch_size,
        max_attempts=max_attempts,
        lock_ttl_seconds=lock_ttl_seconds,
        lease_token=lease_token,
    )
    counts["claimed"] = len(due_ids)

    for idx, outbox_id in enumerate(due_ids):
        if should_stop is not None and should_stop():
            remaining_ids = due_ids[idx:]
            if remaining_ids:
                db.execute(
                    update(SettlementAuditOutbox)
                    .where(
                        SettlementAuditOutbox.id.in_(remaining_ids),
                        SettlementAuditOutbox.status == "processing",
                        SettlementAuditOutbox.lease_token == lease_token,
                    )
                    .values(
                        status="pending",
                        locked_until=None,
                        lease_token=None,
                    )
                )
                db.commit()
            break

        renewed = renew_settlement_audit_lease(
            db,
            outbox_id,
            lock_ttl_seconds=lock_ttl_seconds,
            lease_token=lease_token,
        )
        if renewed is None:
            continue

        outbox = db.get(SettlementAuditOutbox, outbox_id)
        if outbox is None:
            continue

        hb_stop = None
        hb_thread = None
        if lease_renew_interval_seconds and lease_renew_interval_seconds > 0:
            hb_factory = session_factory or (
                SessionLocal
                if db.get_bind().dialect.name == "postgresql"
                else None
            )
            if hb_factory is not None:
                hb_stop, hb_thread = _start_audit_lease_heartbeat(
                    outbox_id,
                    lock_ttl_seconds=lock_ttl_seconds,
                    renew_interval_seconds=lease_renew_interval_seconds,
                    session_factory=hb_factory,
                    lease_token=lease_token,
                )

        try:
            with correlation_scope(f"saudit-{str(outbox.id)[:8]}"):
                newly_created = _deliver_outbox_in_session(
                    db,
                    outbox,
                    delivery_sink=delivery_sink,
                )

            if hb_stop is not None:
                hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)

            now_done = datetime.now(timezone.utc)
            updated = db.execute(
                update(SettlementAuditOutbox)
                .where(
                    SettlementAuditOutbox.id == outbox_id,
                    SettlementAuditOutbox.status == "processing",
                    SettlementAuditOutbox.lease_token == lease_token,
                )
                .values(
                    status="delivered",
                    delivered_at=now_done,
                    attempt_count=SettlementAuditOutbox.attempt_count + 1,
                    next_retry_at=None,
                    locked_until=None,
                    lease_token=None,
                    last_error=None,
                )
            )
            if int(updated.rowcount or 0) != 1:
                logger.warning(
                    "Lost settlement audit lease ownership before finalization; rolling back",
                    extra={"outbox_id": str(outbox_id)},
                )
                db.rollback()
                continue

            db.commit()
            if newly_created:
                counts["delivered"] += 1
                settlement_audit_deliveries_total.inc(status="delivered")
            else:
                counts["deduplicated"] += 1
                settlement_audit_deliveries_total.inc(status="deduplicated")

        except Exception as exc:
            if hb_stop is not None:
                hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)

            db.rollback()
            safe_err = sanitize_audit_text(f"{type(exc).__name__}: {exc}", max_len=500)
            failed_row = db.get(SettlementAuditOutbox, outbox_id)
            if (
                failed_row is not None
                and failed_row.status == "processing"
                and failed_row.lease_token == lease_token
            ):
                next_attempts = int(failed_row.attempt_count or 0) + 1
                fail_now = datetime.now(timezone.utc)
                if next_attempts < max_attempts:
                    delay_s = calculate_settlement_audit_retry_delay(
                        next_attempts,
                        base_backoff_seconds=base_backoff_seconds,
                        max_backoff_seconds=max_backoff_seconds,
                    )
                    db.execute(
                        update(SettlementAuditOutbox)
                        .where(
                            SettlementAuditOutbox.id == outbox_id,
                            SettlementAuditOutbox.status == "processing",
                            SettlementAuditOutbox.lease_token == lease_token,
                        )
                        .values(
                            status="pending",
                            attempt_count=next_attempts,
                            next_retry_at=fail_now + timedelta(seconds=delay_s),
                            locked_until=None,
                            lease_token=None,
                            last_error=safe_err,
                        )
                    )
                    db.commit()
                    counts["retried"] += 1
                    settlement_audit_failures_total.inc(stage="retry_scheduled")
                    logger.warning(
                        "Settlement audit outbox delivery failed; scheduled exponential backoff retry",
                        extra={
                            "outbox_id": str(outbox_id),
                            "attempt": next_attempts,
                            "max_attempts": max_attempts,
                            "retry_delay_seconds": delay_s,
                            "error_type": type(exc).__name__,
                        },
                    )
                else:
                    db.execute(
                        update(SettlementAuditOutbox)
                        .where(
                            SettlementAuditOutbox.id == outbox_id,
                            SettlementAuditOutbox.status == "processing",
                            SettlementAuditOutbox.lease_token == lease_token,
                        )
                        .values(
                            status="failed",
                            attempt_count=next_attempts,
                            next_retry_at=None,
                            locked_until=None,
                            lease_token=None,
                            last_error=safe_err,
                        )
                    )
                    db.commit()
                    counts["failed"] += 1
                    settlement_audit_failures_total.inc(stage="dead_letter")
                    logger.error(
                        "Settlement audit outbox delivery reached terminal max attempts",
                        extra={
                            "outbox_id": str(outbox_id),
                            "attempt": next_attempts,
                            "max_attempts": max_attempts,
                            "error_type": type(exc).__name__,
                        },
                    )
            else:
                counts["failed"] += 1
                settlement_audit_failures_total.inc(stage="lease_lost")

    duration_ms = round(
        (datetime.now(timezone.utc) - batch_start).total_seconds() * 1000,
        2,
    )
    settlement_audit_batch_duration_seconds.observe(duration_ms / 1000.0)
    run_status = (
        "failed"
        if counts["failed"] > 0
        and counts["delivered"] == 0
        and counts["deduplicated"] == 0
        else "succeeded"
    )
    record_worker_heartbeat(
        "settlement_audit_worker",
        healthy=run_status == "succeeded",
        details={"duration_ms": duration_ms, **counts},
    )
    if run_status == "failed":
        worker_execution_failures_total.inc(job_name="settlement_audit_worker")
    finish_job_run(
        db,
        run_id,
        status=run_status,
        started_at=run_started_at,
        summary=counts,
        error_message=(
            f"{counts['failed']} settlement audit event(s) exhausted retries"
            if counts["failed"] > 0
            else None
        ),
    )
    return counts


def run_settlement_audit_worker_loop(
    *,
    stop_event: threading.Event,
    poll_interval_seconds: float | None = None,
    batch_size: int | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    lock_ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
    max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
    lease_renew_interval_seconds: float | None = 30.0,
    session_factory: Callable[[], Session] = SessionLocal,
    worker_id: str | None = None,
) -> None:
    """Continuously drain pending SettlementAuditOutbox events until stop_event is set."""
    effective_interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else settings.SETTLEMENT_AUDIT_POLL_INTERVAL_SECONDS
    )
    effective_batch = (
        batch_size if batch_size is not None else settings.SETTLEMENT_AUDIT_BATCH_SIZE
    )
    if effective_interval <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if effective_batch <= 0:
        raise ValueError("batch_size must be positive")

    resolved_worker_id = worker_id or f"settlement-audit-{uuid4().hex[:8]}"
    while not stop_event.is_set():
        db = session_factory()
        try:
            counts = process_pending_settlement_audit_outbox(
                db,
                batch_size=effective_batch,
                max_attempts=max_attempts,
                lock_ttl_seconds=lock_ttl_seconds,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                lease_renew_interval_seconds=lease_renew_interval_seconds,
                session_factory=session_factory,
                worker_id=resolved_worker_id,
                should_stop=stop_event.is_set,
            )
            if counts.get("claimed", 0) == 0:
                record_worker_poll_heartbeat(
                    db,
                    job_name="settlement_audit_worker",
                    worker_id=resolved_worker_id,
                    summary=counts,
                )
        except Exception:
            db.rollback()
            logger.exception("Unhandled error in settlement audit outbox worker loop")
        finally:
            db.close()

        if stop_event.wait(effective_interval):
            break


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dedicated background worker for draining SettlementAuditOutbox events.",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=settings.SETTLEMENT_AUDIT_POLL_INTERVAL_SECONDS,
        help="Polling interval in seconds between outbox drain cycles.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=settings.SETTLEMENT_AUDIT_BATCH_SIZE,
        help="Maximum number of outbox events claimed per cycle.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process a single batch of due outbox events and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone settlement audit outbox worker."""
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if args.batch_size <= 0:
        raise ValueError("batch_size must be positive")

    if args.once:
        db = SessionLocal()
        try:
            process_pending_settlement_audit_outbox(db, batch_size=args.batch_size)
        finally:
            db.close()
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        logger.info("Received signal %s; stopping settlement audit worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Starting settlement audit outbox worker (interval=%ss, batch_size=%s)",
        args.poll_interval_seconds,
        args.batch_size,
    )
    try:
        run_settlement_audit_worker_loop(
            stop_event=stop_event,
            poll_interval_seconds=args.poll_interval_seconds,
            batch_size=args.batch_size,
        )
    finally:
        logger.info("Settlement audit outbox worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

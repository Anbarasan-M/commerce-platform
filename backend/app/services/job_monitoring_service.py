from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any
import uuid

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.admin_audit_outbox import AdminAuditOutbox
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.reconciliation_log import ReconciliationLog
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.worker_job_run import WorkerJobRun

logger = logging.getLogger(__name__)

TRACKED_JOB_NAMES = ("webhook_worker", "reconciliation_worker", "settlement_audit_worker")
_MAX_ERROR_LENGTH = 1000


def _sanitize_error(message: str | None) -> str | None:
    if not message:
        return None
    cleaned = message.strip()
    if len(cleaned) > _MAX_ERROR_LENGTH:
        return cleaned[: _MAX_ERROR_LENGTH - 3] + "..."
    return cleaned


def recover_crashed_job_runs(db: Session) -> int:
    """Mark stale 'running' worker job runs whose lease expired as 'crashed'."""
    if not hasattr(db, "execute") or not hasattr(db, "commit"):
        return 0

    now = datetime.now(timezone.utc)
    try:
        res = db.execute(
            update(WorkerJobRun)
            .where(
                WorkerJobRun.status == "running",
                WorkerJobRun.lease_expires_at <= now,
            )
            .values(
                status="crashed",
                completed_at=now,
                error_message="Worker process terminated before completing job run",
            )
        )
        if res.rowcount:
            db.commit()
        return int(res.rowcount or 0)
    except Exception:
        logger.exception("Failed to recover crashed worker job runs")
        db.rollback()
        return 0


def start_job_run(
    db: Session,
    *,
    job_name: str,
    worker_id: str,
    correlation_id: str | None = None,
    lease_ttl_seconds: int | None = None,
) -> tuple[uuid.UUID | None, datetime]:
    """Persist the start of a worker execution cycle without affecting business txns."""
    now = datetime.now(timezone.utc)
    if not hasattr(db, "add") or not hasattr(db, "commit"):
        return None, now

    ttl = (
        lease_ttl_seconds
        if lease_ttl_seconds is not None
        else settings.JOB_RUN_LEASE_TTL_SECONDS
    )
    recover_crashed_job_runs(db)

    run = WorkerJobRun(
        id=uuid.uuid4(),
        job_name=job_name,
        worker_id=worker_id[:100],
        correlation_id=correlation_id[:64] if correlation_id else None,
        status="running",
        started_at=now,
        heartbeat_at=now,
        lease_expires_at=now + timedelta(seconds=ttl),
    )
    try:
        db.add(run)
        db.commit()
        return run.id, now
    except Exception:
        logger.exception("Failed to record job run start for %s", job_name)
        db.rollback()
        return None, now


def finish_job_run(
    db: Session,
    run_id: uuid.UUID | None,
    *,
    status: str,
    started_at: datetime,
    summary: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    """Persist completion status and duration for a worker execution cycle."""
    if run_id is None or not hasattr(db, "execute") or not hasattr(db, "commit"):
        return

    now = datetime.now(timezone.utc)
    duration_ms = Decimal(
        str(round(max(0.0, (now - started_at).total_seconds() * 1000), 2))
    )
    try:
        db.execute(
            update(WorkerJobRun)
            .where(WorkerJobRun.id == run_id)
            .values(
                status=status,
                completed_at=now,
                heartbeat_at=now,
                duration_ms=duration_ms,
                summary=summary,
                error_message=_sanitize_error(error_message),
            )
        )
        db.commit()
    except Exception:
        logger.exception("Failed to record job run completion for %s", run_id)
        db.rollback()


def prune_old_job_runs(
    db: Session,
    *,
    retention_days: int | None = None,
) -> int:
    """Delete historical finished job runs older than the retention window."""
    days = (
        retention_days
        if retention_days is not None
        else settings.JOB_RUN_RETENTION_DAYS
    )
    if days <= 0:
        raise ValueError("retention_days must be positive")

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    res = db.execute(
        delete(WorkerJobRun).where(
            WorkerJobRun.status != "running",
            WorkerJobRun.started_at < cutoff,
        )
    )
    db.commit()
    return int(res.rowcount or 0)


def _job_duration_metrics(db: Session, job_name: str) -> dict[str, float | None]:
    row = db.execute(
        select(
            func.avg(WorkerJobRun.duration_ms),
        ).where(
            WorkerJobRun.job_name == job_name,
            WorkerJobRun.status.in_(("succeeded", "failed")),
            WorkerJobRun.duration_ms.is_not(None),
        )
    ).one()

    last_duration = db.execute(
        select(WorkerJobRun.duration_ms)
        .where(
            WorkerJobRun.job_name == job_name,
            WorkerJobRun.duration_ms.is_not(None),
        )
        .order_by(WorkerJobRun.started_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    avg_val = row[0]
    return {
        "last_duration_ms": float(last_duration) if last_duration is not None else None,
        "avg_duration_ms": round(float(avg_val), 2) if avg_val is not None else None,
    }


def get_webhook_monitoring_stats(
    db: Session,
    *,
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Return aggregated Razorpay webhook processing and queue statistics."""
    now = datetime.now(timezone.utc)

    row = db.execute(
        select(
            func.count(PaymentWebhookEvent.id),
            func.coalesce(
                func.sum(case((PaymentWebhookEvent.status == "processed", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((PaymentWebhookEvent.status == "ignored", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((PaymentWebhookEvent.status == "failed", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (PaymentWebhookEvent.status == "failed")
                            & (PaymentWebhookEvent.attempt_count < max_attempts),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (PaymentWebhookEvent.status == "failed")
                            & (PaymentWebhookEvent.attempt_count >= max_attempts),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(case((PaymentWebhookEvent.status == "pending", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (PaymentWebhookEvent.status == "processing")
                            & (
                                PaymentWebhookEvent.locked_until.is_(None)
                                | (PaymentWebhookEvent.locked_until > now)
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (PaymentWebhookEvent.status == "processing")
                            & PaymentWebhookEvent.locked_until.is_not(None)
                            & (PaymentWebhookEvent.locked_until <= now),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
    ).one()

    duration_metrics = _job_duration_metrics(db, "webhook_worker")

    return {
        "total_events": int(row[0] or 0),
        "processed_events": int(row[1] or 0),
        "ignored_events": int(row[2] or 0),
        "failed_events": int(row[3] or 0),
        "waiting_for_retry": int(row[4] or 0),
        "exhausted_retries": int(row[5] or 0),
        "pending_events": int(row[6] or 0),
        "currently_processing": int(row[7] or 0),
        "expired_leases": int(row[8] or 0),
        **duration_metrics,
    }


def get_reconciliation_monitoring_stats(db: Session) -> dict[str, Any]:
    """Return aggregated payment and refund reconciliation statistics."""
    grouped = db.execute(
        select(
            ReconciliationLog.entity_type,
            ReconciliationLog.outcome,
            func.count(ReconciliationLog.id),
        ).group_by(ReconciliationLog.entity_type, ReconciliationLog.outcome)
    ).all()

    payment_attempts = 0
    refund_attempts = 0
    by_result = {
        "reconciled": 0,
        "unchanged": 0,
        "mismatch": 0,
        "failed": 0,
    }

    for entity_type, result, count in grouped:
        cnt = int(count or 0)
        if entity_type == "payment":
            payment_attempts += cnt
        elif entity_type == "refund":
            refund_attempts += cnt
        if result in by_result:
            by_result[result] += cnt

    last_success = db.execute(
        select(func.max(WorkerJobRun.completed_at)).where(
            WorkerJobRun.job_name == "reconciliation_worker",
            WorkerJobRun.status == "succeeded",
        )
    ).scalar_one_or_none()

    duration_metrics = _job_duration_metrics(db, "reconciliation_worker")

    audit_counts = db.execute(
        select(
            func.count(
                case(
                    (AdminAuditOutbox.delivered_at.is_(None), AdminAuditOutbox.id),
                    else_=None,
                )
            ),
            func.count(
                case(
                    (
                        (AdminAuditOutbox.delivered_at.is_(None))
                        & (AdminAuditOutbox.attempt_count > 0),
                        AdminAuditOutbox.id,
                    ),
                    else_=None,
                )
            ),
            func.count(
                case(
                    (AdminAuditOutbox.delivered_at.is_not(None), AdminAuditOutbox.id),
                    else_=None,
                )
            ),
        )
    ).one()

    return {
        "payment_attempts": payment_attempts,
        "refund_attempts": refund_attempts,
        "successful_reconciliations": by_result["reconciled"],
        "unchanged_records": by_result["unchanged"],
        "mismatches": by_result["mismatch"],
        "failed_reconciliations": by_result["failed"],
        "last_successful_execution_at": (
            last_success.isoformat() if last_success is not None else None
        ),
        "pending_admin_audits": int(audit_counts[0] or 0),
        "failed_admin_audit_deliveries": int(audit_counts[1] or 0),
        "delivered_admin_audits": int(audit_counts[2] or 0),
        **duration_metrics,
    }


def _single_worker_status(db: Session, job_name: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)

    recent_runs = db.execute(
        select(WorkerJobRun)
        .where(WorkerJobRun.job_name == job_name)
        .order_by(WorkerJobRun.started_at.desc())
        .limit(20)
    ).scalars().all()

    active_runs = sum(
        1
        for r in recent_runs
        if r.status == "running"
        and r.lease_expires_at is not None
        and (
            r.lease_expires_at.replace(tzinfo=timezone.utc)
            if r.lease_expires_at.tzinfo is None
            else r.lease_expires_at
        )
        > now
    )

    last_success = db.execute(
        select(func.max(WorkerJobRun.completed_at)).where(
            WorkerJobRun.job_name == job_name,
            WorkerJobRun.status == "succeeded",
        )
    ).scalar_one_or_none()

    last_failure = db.execute(
        select(func.max(WorkerJobRun.started_at)).where(
            WorkerJobRun.job_name == job_name,
            WorkerJobRun.status.in_(("failed", "crashed")),
        )
    ).scalar_one_or_none()

    consecutive_failures = 0
    for run in recent_runs:
        if run.status == "running":
            continue
        if run.status in {"failed", "crashed"}:
            consecutive_failures += 1
        else:
            break

    latest = recent_runs[0] if recent_runs else None
    current_status = "idle"
    if active_runs > 0:
        current_status = "running"
    elif latest is not None:
        current_status = latest.status

    return {
        "job_name": job_name,
        "current_status": current_status,
        "active_runs": active_runs,
        "last_started_at": latest.started_at.isoformat() if latest else None,
        "last_completed_at": (
            latest.completed_at.isoformat()
            if latest and latest.completed_at
            else None
        ),
        "last_duration_ms": (
            float(latest.duration_ms)
            if latest and latest.duration_ms is not None
            else None
        ),
        "last_successful_execution_at": (
            last_success.isoformat() if last_success is not None else None
        ),
        "last_failed_execution_at": (
            last_failure.isoformat() if last_failure is not None else None
        ),
        "consecutive_failures": consecutive_failures,
    }


def get_worker_execution_status(db: Session) -> dict[str, Any]:
    """Return execution status for all tracked background workers."""
    recover_crashed_job_runs(db)
    return {
        "workers": {
            job_name: _single_worker_status(db, job_name)
            for job_name in TRACKED_JOB_NAMES
        }
    }


def get_recent_job_failures(
    db: Session,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Return recent sanitized job, webhook, and reconciliation failures."""
    recover_crashed_job_runs(db)

    failed_runs = db.execute(
        select(WorkerJobRun)
        .where(WorkerJobRun.status.in_(("failed", "crashed")))
        .order_by(WorkerJobRun.started_at.desc())
        .limit(limit)
    ).scalars().all()

    failed_webhooks = db.execute(
        select(
            PaymentWebhookEvent.id,
            PaymentWebhookEvent.event_id,
            PaymentWebhookEvent.event_type,
            PaymentWebhookEvent.attempt_count,
            PaymentWebhookEvent.processing_error,
            PaymentWebhookEvent.next_retry_at,
            PaymentWebhookEvent.received_at,
        )
        .where(PaymentWebhookEvent.status == "failed")
        .order_by(PaymentWebhookEvent.received_at.desc())
        .limit(limit)
    ).all()

    failed_reconciliations = db.execute(
        select(
            ReconciliationLog.id,
            ReconciliationLog.entity_type,
            ReconciliationLog.entity_id,
            ReconciliationLog.outcome,
            ReconciliationLog.error_message,
            ReconciliationLog.created_at,
        )
        .where(
            ReconciliationLog.provider != "settlement_audit",
            ReconciliationLog.outcome.in_(("failed", "mismatch")),
        )
        .order_by(ReconciliationLog.created_at.desc())
        .limit(limit)
    ).all()

    return {
        "worker_runs": [
            {
                "id": str(r.id),
                "job_name": r.job_name,
                "worker_id": r.worker_id,
                "correlation_id": r.correlation_id,
                "status": r.status,
                "started_at": r.started_at.isoformat(),
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "error_message": r.error_message,
            }
            for r in failed_runs
        ],
        "webhook_failures": [
            {
                "id": str(row.id),
                "event_id": row.event_id,
                "event_type": row.event_type,
                "attempt_count": row.attempt_count,
                "error_message": _sanitize_error(row.processing_error),
                "next_retry_at": (
                    row.next_retry_at.isoformat() if row.next_retry_at else None
                ),
                "received_at": row.received_at.isoformat(),
            }
            for row in failed_webhooks
        ],
        "reconciliation_failures": [
            {
                "id": str(row.id),
                "entity_type": row.entity_type,
                "entity_id": str(row.entity_id),
                "outcome": row.outcome,
                "error_message": _sanitize_error(row.error_message),
                "created_at": row.created_at.isoformat(),
            }
            for row in failed_reconciliations
        ],
    }


def get_settlement_audit_monitoring_stats(
    db: Session,
    *,
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Return queue depth, retry, lease, and failure statistics for SettlementAuditOutbox."""
    now = datetime.now(timezone.utc)
    row = db.execute(
        select(
            func.count(SettlementAuditOutbox.id),
            func.coalesce(
                func.sum(case((SettlementAuditOutbox.status == "delivered", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((SettlementAuditOutbox.status == "pending", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (SettlementAuditOutbox.status == "pending")
                            & (SettlementAuditOutbox.attempt_count > 0)
                            & (SettlementAuditOutbox.attempt_count < max_attempts),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (SettlementAuditOutbox.status == "processing")
                            & (
                                SettlementAuditOutbox.locked_until.is_(None)
                                | (SettlementAuditOutbox.locked_until >= now)
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (SettlementAuditOutbox.status == "processing")
                            & (SettlementAuditOutbox.locked_until < now),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(case((SettlementAuditOutbox.status == "failed", 1), else_=0)),
                0,
            ),
        )
    ).one()
    durations = _job_duration_metrics(db, "settlement_audit_worker")
    return {
        "total_events": int(row[0] or 0),
        "delivered_count": int(row[1] or 0),
        "pending_count": int(row[2] or 0),
        "pending_retry_count": int(row[3] or 0),
        "processing_count": int(row[4] or 0),
        "expired_lease_count": int(row[5] or 0),
        "dead_letter_failed_count": int(row[6] or 0),
        **durations,
    }

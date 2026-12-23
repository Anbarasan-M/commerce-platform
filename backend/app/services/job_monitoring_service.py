from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any
import uuid

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.admin_audit_outbox import AdminAuditOutbox
from app.models.notification_outbox import NotificationOutbox
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.reconciliation_log import ReconciliationLog
from app.models.settlement_audit_outbox import SettlementAuditOutbox
from app.models.worker_job_run import WorkerJobRun

logger = logging.getLogger(__name__)

TRACKED_JOB_NAMES = (
    "webhook_worker",
    "reconciliation_worker",
    "settlement_audit_worker",
    "reservation_expiry_worker",
    "job_run_maintenance_worker",
    "notification_worker",
)
_MAX_ERROR_LENGTH = 1000


def get_stale_threshold_seconds(job_name: str) -> int:
    """Return configured stale execution threshold (seconds) for a worker job."""
    thresholds = {
        "webhook_worker": settings.HEALTH_WORKER_HEARTBEAT_TTL_SECONDS,
        "reconciliation_worker": settings.HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS,
        "settlement_audit_worker": settings.HEALTH_SETTLEMENT_AUDIT_STALE_SECONDS,
        "reservation_expiry_worker": settings.HEALTH_RESERVATION_EXPIRY_STALE_SECONDS,
        "job_run_maintenance_worker": settings.HEALTH_JOB_PRUNE_STALE_SECONDS,
        "notification_worker": settings.HEALTH_NOTIFICATION_STALE_SECONDS,
    }
    return thresholds.get(job_name, settings.HEALTH_WORKER_HEARTBEAT_TTL_SECONDS)


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def record_worker_poll_heartbeat(
    db: Session,
    *,
    job_name: str,
    worker_id: str,
    summary: dict[str, Any] | None = None,
) -> None:
    """
    Persist an idle-poll heartbeat in WorkerJobRun without bloating execution history.

    Updates heartbeat_at on the latest succeeded row for (job_name, worker_id) when one
    exists; otherwise creates an initial succeeded heartbeat record.
    """
    if not hasattr(db, "execute") or not hasattr(db, "commit"):
        return

    now = datetime.now(timezone.utc)
    safe_worker_id = worker_id[:100]
    try:
        latest_id = db.execute(
            select(WorkerJobRun.id)
            .where(
                WorkerJobRun.job_name == job_name,
                WorkerJobRun.worker_id == safe_worker_id,
                WorkerJobRun.status == "succeeded",
            )
            .order_by(WorkerJobRun.started_at.desc(), WorkerJobRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if latest_id is not None:
            db.execute(
                update(WorkerJobRun)
                .where(WorkerJobRun.id == latest_id)
                .values(heartbeat_at=now, completed_at=now, summary=summary)
            )
        else:
            db.add(
                WorkerJobRun(
                    id=uuid.uuid4(),
                    job_name=job_name,
                    worker_id=safe_worker_id,
                    status="succeeded",
                    started_at=now,
                    completed_at=now,
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=settings.JOB_RUN_LEASE_TTL_SECONDS),
                    duration_ms=Decimal("0.00"),
                    summary=summary,
                )
            )
        db.commit()
    except Exception:
        logger.exception("Failed to record poll heartbeat for %s", job_name)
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
    stale_after = get_stale_threshold_seconds(job_name)
    current_status = "idle"
    if active_runs > 0:
        current_status = "running"
    elif latest is not None:
        current_status = latest.status

    health_status = "unknown"
    health_reason: str | None = None
    last_hb_at = None
    if latest is None:
        health_status = "unknown"
        health_reason = "no_execution_history"
    elif active_runs > 0:
        health_status = "running"
    elif latest.status in {"failed", "crashed"}:
        health_status = "degraded"
        health_reason = (
            "stale_running_execution"
            if latest.status == "crashed"
            else "last_execution_failed"
        )
    else:
        hb_candidate = latest.heartbeat_at or latest.completed_at or latest.started_at
        if hb_candidate is not None:
            hb_utc = _normalize_utc(hb_candidate)
            last_hb_at = hb_utc.isoformat()
            age_seconds = (now - hb_utc).total_seconds()
            if age_seconds > stale_after:
                health_status = "degraded"
                health_reason = "stale_execution"
            else:
                health_status = "healthy"
        else:
            health_status = "unknown"
            health_reason = "insufficient_execution_data"

    if latest is not None and last_hb_at is None:
        hb_candidate = latest.heartbeat_at or latest.completed_at or latest.started_at
        if hb_candidate is not None:
            last_hb_at = _normalize_utc(hb_candidate).isoformat()

    status_payload = {
        "job_name": job_name,
        "health_status": health_status,
        "health_reason": health_reason,
        "stale_threshold_seconds": stale_after,
        "current_status": current_status,
        "active_runs": active_runs,
        "last_started_at": latest.started_at.isoformat() if latest else None,
        "last_completed_at": (
            latest.completed_at.isoformat()
            if latest and latest.completed_at
            else None
        ),
        "last_heartbeat_at": last_hb_at,
        "last_duration_ms": (
            float(latest.duration_ms)
            if latest and latest.duration_ms is not None
            else None
        ),
        "last_summary": latest.summary if latest else None,
        "last_successful_execution_at": (
            last_success.isoformat() if last_success is not None else None
        ),
        "last_failed_execution_at": (
            last_failure.isoformat() if last_failure is not None else None
        ),
        "consecutive_failures": consecutive_failures,
    }
    return status_payload


def get_worker_health_from_db(
    db: Session,
    job_name: str,
    *,
    stale_after_seconds: int | None = None,
) -> dict[str, Any]:
    """
    Authoritative multi-container worker health derived strictly from WorkerJobRun.

    Returns status in {'healthy', 'running', 'degraded', 'unknown'}.
    """
    recover_crashed_job_runs(db)
    info = _single_worker_status(db, job_name)
    effective_stale = (
        stale_after_seconds
        if stale_after_seconds is not None
        else info["stale_threshold_seconds"]
    )
    status_val = info["health_status"]
    reason = info["health_reason"]
    if (
        stale_after_seconds is not None
        and status_val in {"healthy", "degraded"}
        and reason in {None, "stale_execution"}
        and info["last_heartbeat_at"] is not None
    ):
        hb_dt = datetime.fromisoformat(info["last_heartbeat_at"])
        age = (datetime.now(timezone.utc) - _normalize_utc(hb_dt)).total_seconds()
        if age > effective_stale:
            status_val = "degraded"
            reason = "stale_execution"
        else:
            status_val = "healthy"
            reason = None

    result: dict[str, Any] = {
        "status": status_val,
        "active_runs": info["active_runs"],
        "consecutive_failures": info["consecutive_failures"],
        "stale_threshold_seconds": effective_stale,
    }
    if info["last_heartbeat_at"] is not None:
        result["last_heartbeat_at"] = info["last_heartbeat_at"]
    if info["last_successful_execution_at"] is not None:
        result["last_successful_execution_at"] = info["last_successful_execution_at"]
    if info["last_failed_execution_at"] is not None:
        result["last_failed_execution_at"] = info["last_failed_execution_at"]
    if reason is not None:
        result["reason"] = reason
    return result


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


def get_notification_monitoring_stats(
    db: Session,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Return authoritative DB-backed NotificationOutbox queue, age, failure, and worker stats.

    Never exposes plaintext notification payloads, recipient addresses, encrypted secrets,
    encryption keys, or provider credentials.
    """
    now = datetime.now(timezone.utc)
    row = db.execute(
        select(
            func.count(NotificationOutbox.id),
            func.coalesce(
                func.sum(case((NotificationOutbox.status == "pending", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (NotificationOutbox.status == "processing")
                            & (
                                NotificationOutbox.locked_until.is_(None)
                                | (NotificationOutbox.locked_until >= now)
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
                            (NotificationOutbox.status == "processing")
                            & NotificationOutbox.locked_until.is_not(None)
                            & (NotificationOutbox.locked_until < now),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(case((NotificationOutbox.status == "retry_scheduled", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((NotificationOutbox.status == "sent", 1), else_=0)),
                0,
            ),
            func.coalesce(
                func.sum(case((NotificationOutbox.status == "dead_lettered", 1), else_=0)),
                0,
            ),
        )
    ).one()

    oldest_pending_at = db.execute(
        select(func.min(NotificationOutbox.created_at)).where(
            NotificationOutbox.status.in_(("pending", "retry_scheduled"))
        )
    ).scalar_one_or_none()
    oldest_pending_age_seconds: float | None = None
    if oldest_pending_at is not None:
        oldest_pending_age_seconds = round(
            max(0.0, (now - _normalize_utc(oldest_pending_at)).total_seconds()),
            2,
        )

    recent_failure_rows = db.execute(
        select(
            NotificationOutbox.id,
            NotificationOutbox.event_type,
            NotificationOutbox.template_key,
            NotificationOutbox.channel,
            NotificationOutbox.status,
            NotificationOutbox.attempt_count,
            NotificationOutbox.max_attempts,
            NotificationOutbox.last_error,
            NotificationOutbox.next_retry_at,
            NotificationOutbox.dead_lettered_at,
            NotificationOutbox.updated_at,
        )
        .where(
            NotificationOutbox.status.in_(("dead_lettered", "retry_scheduled")),
            NotificationOutbox.last_error.is_not(None),
        )
        .order_by(NotificationOutbox.updated_at.desc())
        .limit(limit)
    ).all()

    worker_health = get_worker_health_from_db(
        db,
        "notification_worker",
        stale_after_seconds=settings.HEALTH_NOTIFICATION_STALE_SECONDS,
    )
    durations = _job_duration_metrics(db, "notification_worker")

    return {
        "total_notifications": int(row[0] or 0),
        "pending_count": int(row[1] or 0),
        "processing_count": int(row[2] or 0),
        "expired_lease_count": int(row[3] or 0),
        "retry_scheduled_count": int(row[4] or 0),
        "sent_count": int(row[5] or 0),
        "dead_lettered_count": int(row[6] or 0),
        "oldest_pending_age_seconds": oldest_pending_age_seconds,
        "recent_failures": [
            {
                "id": str(fr.id),
                "event_type": fr.event_type,
                "template_key": fr.template_key,
                "channel": fr.channel,
                "status": fr.status,
                "attempt_count": int(fr.attempt_count or 0),
                "max_attempts": int(fr.max_attempts or 0),
                "error_message": _sanitize_error(fr.last_error),
                "next_retry_at": fr.next_retry_at.isoformat() if fr.next_retry_at else None,
                "dead_lettered_at": (
                    fr.dead_lettered_at.isoformat() if fr.dead_lettered_at else None
                ),
                "updated_at": fr.updated_at.isoformat() if fr.updated_at else None,
            }
            for fr in recent_failure_rows
        ],
        "worker": worker_health,
        **durations,
    }

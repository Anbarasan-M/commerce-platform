from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.reconciliation_log import ReconciliationLog

logger = logging.getLogger(__name__)

_HEARTBEAT_LOCK = threading.Lock()
_WORKER_HEARTBEATS: dict[str, dict[str, Any]] = {}


def record_worker_heartbeat(
    worker_name: str,
    *,
    healthy: bool = True,
    details: dict[str, Any] | None = None,
) -> None:
    """Record a background worker heartbeat timestamp and status."""
    now = datetime.now(timezone.utc)
    with _HEARTBEAT_LOCK:
        _WORKER_HEARTBEATS[worker_name] = {
            "last_heartbeat_at": now,
            "healthy": healthy,
            "details": dict(details) if details else {},
        }


def get_worker_heartbeat(worker_name: str) -> dict[str, Any] | None:
    with _HEARTBEAT_LOCK:
        entry = _WORKER_HEARTBEATS.get(worker_name)
        return dict(entry) if entry else None


def reset_worker_heartbeats() -> None:
    """Clear recorded heartbeats (used in tests)."""
    with _HEARTBEAT_LOCK:
        _WORKER_HEARTBEATS.clear()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def check_database_health(
    db: Session,
    *,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Verify database connectivity with a lightweight SELECT 1 and timeout guard."""
    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else settings.HEALTH_DB_TIMEOUT_SECONDS
    )
    start = time.perf_counter()

    def _probe() -> None:
        db.execute(text("SELECT 1")).scalar_one()

    # Run directly on real SQLAlchemy Sessions so a slow connect never races with
    # get_db()'s Session.close() on a background thread.
    if isinstance(db, Session):
        try:
            _probe()
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            return {
                "status": "healthy",
                "latency_ms": latency_ms,
            }
        except Exception:
            logger.exception("Database health check failed")
            return {
                "status": "unhealthy",
                "reason": "connection_failed",
            }

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_probe)
    try:
        future.result(timeout=effective_timeout)
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return {
            "status": "healthy",
            "latency_ms": latency_ms,
        }
    except FuturesTimeoutError:
        logger.error(
            "Database health check timed out after %.2fs",
            effective_timeout,
        )
        return {
            "status": "unhealthy",
            "reason": "timeout",
        }
    except Exception:
        logger.exception("Database health check failed")
        return {
            "status": "unhealthy",
            "reason": "connection_failed",
        }
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def check_webhook_worker_health(db: Session) -> dict[str, Any]:
    """Assess webhook worker health authoritatively from DB job runs and queue backlog."""
    from app.services.job_monitoring_service import get_worker_health_from_db

    now = datetime.now(timezone.utc)
    try:
        expired_leases = db.execute(
            select(func.count(PaymentWebhookEvent.id)).where(
                PaymentWebhookEvent.status == "processing",
                PaymentWebhookEvent.locked_until.is_not(None),
                PaymentWebhookEvent.locked_until <= now,
            )
        ).scalar_one()

        stale_cutoff = now - timedelta(seconds=settings.HEALTH_WEBHOOK_STALE_SECONDS)
        overdue_pending = db.execute(
            select(func.count(PaymentWebhookEvent.id)).where(
                PaymentWebhookEvent.status == "pending",
                PaymentWebhookEvent.received_at <= stale_cutoff,
            )
        ).scalar_one()
    except Exception:
        logger.exception("Failed to inspect webhook worker queue health")
        return {"status": "degraded", "reason": "queue_check_failed"}

    db_health = get_worker_health_from_db(
        db,
        "webhook_worker",
        stale_after_seconds=settings.HEALTH_WORKER_HEARTBEAT_TTL_SECONDS,
    )
    status_val = db_health["status"]
    reason = db_health.get("reason")
    if expired_leases > 0 or overdue_pending > 0:
        status_val = "degraded"
        reason = "queue_backlog_stalled"

    result: dict[str, Any] = {
        **db_health,
        "status": status_val,
        "expired_leases": int(expired_leases),
        "overdue_pending": int(overdue_pending),
    }
    if reason is not None:
        result["reason"] = reason
    return result


def check_reconciliation_worker_health(db: Session) -> dict[str, Any]:
    """Assess reconciliation worker health authoritatively from DB job runs and logs."""
    from app.services.job_monitoring_service import get_worker_health_from_db

    try:
        last_log_at = db.execute(
            select(func.max(ReconciliationLog.created_at))
        ).scalar_one()
    except Exception:
        logger.exception("Failed to inspect reconciliation log health")
        return {"status": "degraded", "reason": "log_check_failed"}

    result = get_worker_health_from_db(
        db,
        "reconciliation_worker",
        stale_after_seconds=settings.HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS,
    )
    if last_log_at is not None:
        result["last_reconciliation_at"] = (
            last_log_at.isoformat()
            if hasattr(last_log_at, "isoformat")
            else str(last_log_at)
        )
    return result


def check_scheduled_worker_health(
    db: Session,
    job_name: str,
    *,
    stale_after_seconds: int,
) -> dict[str, Any]:
    """Assess a background worker's health authoritatively from persistent WorkerJobRun rows."""
    from app.services.job_monitoring_service import get_worker_health_from_db

    return get_worker_health_from_db(
        db,
        job_name,
        stale_after_seconds=stale_after_seconds,
    )


def get_liveness_status() -> dict[str, Any]:
    """Lightweight liveness check with zero external/database dependencies."""
    return {
        "status": "alive",
        "timestamp": _utc_now_iso(),
        "components": {
            "api": {"status": "healthy"},
        },
    }


def get_readiness_status(db: Session) -> tuple[int, dict[str, Any]]:
    """Readiness check verifying database connectivity and critical config."""
    db_health = check_database_health(db)
    config_ok = bool(settings.JWT_SECRET_KEY)
    config_health = {"status": "healthy" if config_ok else "unhealthy"}

    ready = db_health["status"] == "healthy" and config_ok
    return (200 if ready else 503), {
        "status": "ready" if ready else "not_ready",
        "timestamp": _utc_now_iso(),
        "components": {
            "database": db_health,
            "configuration": config_health,
        },
    }


def get_overall_health_status(db: Session) -> tuple[int, dict[str, Any]]:
    """Overall platform health summary including database and DB-backed background workers."""
    db_health = check_database_health(db)
    if db_health["status"] != "healthy":
        return 503, {
            "status": "unhealthy",
            "timestamp": _utc_now_iso(),
            "components": {
                "database": db_health,
                "webhook_worker": {"status": "unknown"},
                "reconciliation_worker": {"status": "unknown"},
                "reservation_expiry_worker": {"status": "unknown"},
                "settlement_audit_worker": {"status": "unknown"},
                "job_run_maintenance_worker": {"status": "unknown"},
                "notification_worker": {"status": "unknown"},
            },
        }

    webhook_health = check_webhook_worker_health(db)
    recon_health = check_reconciliation_worker_health(db)
    expiry_health = check_scheduled_worker_health(
        db,
        "reservation_expiry_worker",
        stale_after_seconds=settings.HEALTH_RESERVATION_EXPIRY_STALE_SECONDS,
    )
    audit_health = check_scheduled_worker_health(
        db,
        "settlement_audit_worker",
        stale_after_seconds=settings.HEALTH_SETTLEMENT_AUDIT_STALE_SECONDS,
    )
    maintenance_health = check_scheduled_worker_health(
        db,
        "job_run_maintenance_worker",
        stale_after_seconds=settings.HEALTH_JOB_PRUNE_STALE_SECONDS,
    )
    notification_health = check_scheduled_worker_health(
        db,
        "notification_worker",
        stale_after_seconds=settings.HEALTH_NOTIFICATION_STALE_SECONDS,
    )

    components = {
        "database": db_health,
        "webhook_worker": webhook_health,
        "reconciliation_worker": recon_health,
        "reservation_expiry_worker": expiry_health,
        "settlement_audit_worker": audit_health,
        "job_run_maintenance_worker": maintenance_health,
        "notification_worker": notification_health,
    }
    worker_statuses = [
        c["status"] for name, c in components.items() if name != "database"
    ]
    if any(s in {"degraded", "unhealthy"} for s in worker_statuses):
        overall = "degraded"
    elif all(s in {"healthy", "running"} for s in worker_statuses):
        overall = "healthy"
    else:
        overall = "degraded"

    return 200, {
        "status": overall,
        "timestamp": _utc_now_iso(),
        "components": components,
    }

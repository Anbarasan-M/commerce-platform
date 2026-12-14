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
    """Assess webhook worker health via heartbeat freshness and queue backlog."""
    now = datetime.now(timezone.utc)
    heartbeat = get_worker_heartbeat("webhook_worker")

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
        return {"status": "unhealthy", "reason": "queue_check_failed"}

    heartbeat_stale = False
    last_hb_iso = None
    if heartbeat is not None:
        last_hb = heartbeat["last_heartbeat_at"]
        last_hb_iso = last_hb.isoformat()
        age = (now - last_hb).total_seconds()
        if age > settings.HEALTH_WORKER_HEARTBEAT_TTL_SECONDS or not heartbeat["healthy"]:
            heartbeat_stale = True

    is_healthy = (expired_leases == 0) and (overdue_pending == 0) and (not heartbeat_stale)
    result: dict[str, Any] = {
        "status": "healthy" if is_healthy else "unhealthy",
        "expired_leases": int(expired_leases),
        "overdue_pending": int(overdue_pending),
    }
    if last_hb_iso is not None:
        result["last_heartbeat_at"] = last_hb_iso
    if heartbeat_stale:
        result["reason"] = "stale_or_failed_heartbeat"
    elif expired_leases > 0 or overdue_pending > 0:
        result["reason"] = "queue_backlog_stalled"
    return result


def check_reconciliation_worker_health(db: Session) -> dict[str, Any]:
    """Assess reconciliation worker health via heartbeat freshness and run history."""
    now = datetime.now(timezone.utc)
    heartbeat = get_worker_heartbeat("reconciliation_worker")

    last_log_at = None
    try:
        last_log_at = db.execute(
            select(func.max(ReconciliationLog.created_at))
        ).scalar_one()
    except Exception:
        logger.exception("Failed to inspect reconciliation log health")
        return {"status": "unhealthy", "reason": "log_check_failed"}

    heartbeat_stale = False
    last_hb_iso = None
    if heartbeat is not None:
        last_hb = heartbeat["last_heartbeat_at"]
        last_hb_iso = last_hb.isoformat()
        age = (now - last_hb).total_seconds()
        if (
            age > settings.HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS
            or not heartbeat["healthy"]
        ):
            heartbeat_stale = True

    result: dict[str, Any] = {
        "status": "unhealthy" if heartbeat_stale else "healthy",
    }
    if last_hb_iso is not None:
        result["last_heartbeat_at"] = last_hb_iso
    if last_log_at is not None:
        result["last_reconciliation_at"] = (
            last_log_at.isoformat()
            if hasattr(last_log_at, "isoformat")
            else str(last_log_at)
        )
    if heartbeat_stale:
        result["reason"] = "stale_or_failed_heartbeat"
    return result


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
    """Overall platform health summary including database and background workers."""
    db_health = check_database_health(db)
    if db_health["status"] != "healthy":
        return 503, {
            "status": "unhealthy",
            "timestamp": _utc_now_iso(),
            "components": {
                "database": db_health,
                "webhook_worker": {"status": "unknown"},
                "reconciliation_worker": {"status": "unknown"},
            },
        }

    webhook_health = check_webhook_worker_health(db)
    recon_health = check_reconciliation_worker_health(db)

    all_healthy = (
        webhook_health["status"] == "healthy" and recon_health["status"] == "healthy"
    )
    return 200, {
        "status": "healthy" if all_healthy else "degraded",
        "timestamp": _utc_now_iso(),
        "components": {
            "database": db_health,
            "webhook_worker": webhook_health,
            "reconciliation_worker": recon_health,
        },
    }

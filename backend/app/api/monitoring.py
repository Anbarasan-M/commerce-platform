from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import require_active_marketplace_admin
from app.core.config import settings
from app.core.metrics import render_prometheus_metrics
from app.database.database import engine
from app.database.dependencies import get_db
from app.models.user import User
from app.services.job_monitoring_service import (
    get_notification_monitoring_stats,
    get_recent_job_failures,
    get_reconciliation_monitoring_stats,
    get_settlement_audit_monitoring_stats,
    get_webhook_monitoring_stats,
    get_worker_execution_status,
)

router = APIRouter(
    prefix="/monitoring",
    tags=["Monitoring"],
)


def require_operational_access(
    current_user: User = Depends(require_active_marketplace_admin),
) -> User:
    """Require active MARKETPLACE_ADMIN role to view platform-wide operational metrics."""
    return current_user


@router.get("/webhooks")
def webhook_monitoring_stats(
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return Razorpay webhook processing and queue statistics."""
    return get_webhook_monitoring_stats(db)


@router.get("/reconciliation")
def reconciliation_monitoring_stats(
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return payment and refund reconciliation statistics."""
    return get_reconciliation_monitoring_stats(db)


@router.get("/settlement-audit")
def settlement_audit_monitoring_stats(
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return SettlementAuditOutbox queue, retry, lease, and failure statistics."""
    return get_settlement_audit_monitoring_stats(db)


@router.get("/notifications")
def notification_monitoring_stats(
    limit: int = Query(20, ge=1, le=100),
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return authoritative DB-backed NotificationOutbox queue, failure, and worker statistics."""
    return get_notification_monitoring_stats(db, limit=limit)


@router.get("/workers")
def worker_execution_status(
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return execution status and failure tracking for background workers."""
    return get_worker_execution_status(db)


@router.get("/failures")
def recent_job_failures(
    limit: int = Query(20, ge=1, le=100),
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Return recent sanitized worker, webhook, and reconciliation failures."""
    return get_recent_job_failures(db, limit=limit)


metrics_router = APIRouter(tags=["Metrics"])


@metrics_router.get("/metrics")
def prometheus_metrics(
    _: User = Depends(require_operational_access),
    db: Session = Depends(get_db),
):
    """Expose Prometheus-compatible application, DB pool, and worker metrics."""
    if not settings.METRICS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Metrics endpoint is disabled",
        )
    payload = render_prometheus_metrics(db, engine=db.get_bind() or engine)
    return Response(
        content=payload,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )

from datetime import datetime, timedelta, timezone
import time

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.worker_job_run import WorkerJobRun
from app.services import health_service
from app.services.job_monitoring_service import TRACKED_JOB_NAMES


def _seed_healthy_job_run(
    db_session,
    job_name: str,
    *,
    status: str = "succeeded",
    heartbeat_age_seconds: int = 5,
    lease_offset_seconds: int = 600,
) -> WorkerJobRun:
    now = datetime.now(timezone.utc)
    ts = now - timedelta(seconds=heartbeat_age_seconds)
    run = WorkerJobRun(
        job_name=job_name,
        worker_id=f"test-{job_name}",
        status=status,
        started_at=ts,
        completed_at=None if status == "running" else ts,
        heartbeat_at=ts,
        lease_expires_at=now + timedelta(seconds=lease_offset_seconds),
    )
    db_session.add(run)
    db_session.commit()
    return run


def test_liveness_endpoint_does_not_depend_on_database(client: TestClient):
    def broken_db():
        raise OperationalError("SELECT 1", {}, Exception("db down"))

    fastapi_app.dependency_overrides[get_db] = broken_db
    try:
        resp = client.get("/health/live")
    finally:
        fastapi_app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "alive"
    assert "timestamp" in body
    assert body["components"] == {"api": {"status": "healthy"}}


def test_readiness_and_overall_health_success_format(client: TestClient, db_session):
    for job_name in TRACKED_JOB_NAMES:
        _seed_healthy_job_run(db_session, job_name, status="succeeded")

    # Even with empty process-local heartbeats, DB-backed health reports healthy
    health_service.reset_worker_heartbeats()

    ready_resp = client.get("/health/ready")
    assert ready_resp.status_code == 200
    ready = ready_resp.json()
    assert ready["status"] == "ready"
    assert "timestamp" in ready
    assert ready["components"]["database"]["status"] == "healthy"
    assert ready["components"]["configuration"]["status"] == "healthy"

    overall_resp = client.get("/health")
    assert overall_resp.status_code == 200
    overall = overall_resp.json()
    assert overall["status"] == "healthy"
    assert "timestamp" in overall
    assert overall["components"]["database"]["status"] == "healthy"
    for job_name in TRACKED_JOB_NAMES:
        assert overall["components"][job_name]["status"] == "healthy"


def test_readiness_and_overall_health_when_database_unavailable_hides_secrets(
    db_session,
):
    class FailingDB:
        def execute(self, *args, **kwargs):
            raise OperationalError(
                "SELECT 1",
                {},
                Exception("FATAL: password=super_secret_db_pwd host=10.0.0.5"),
            )

    def _override():
        yield FailingDB()

    fastapi_app.dependency_overrides[get_db] = _override
    try:
        with TestClient(fastapi_app) as test_client:
            ready_resp = test_client.get("/health/ready")
            overall_resp = test_client.get("/health")
    finally:
        fastapi_app.dependency_overrides.clear()

    assert ready_resp.status_code == 503
    ready_body = ready_resp.json()
    assert ready_body["status"] == "not_ready"
    assert ready_body["components"]["database"]["status"] == "unhealthy"
    assert "super_secret_db_pwd" not in ready_resp.text
    assert "10.0.0.5" not in ready_resp.text

    assert overall_resp.status_code == 503
    overall_body = overall_resp.json()
    assert overall_body["status"] == "unhealthy"
    assert overall_body["components"]["database"]["status"] == "unhealthy"
    assert "super_secret_db_pwd" not in overall_resp.text


def test_database_health_check_timeout_returns_503(monkeypatch):
    monkeypatch.setattr(settings, "HEALTH_DB_TIMEOUT_SECONDS", 0.05)

    class SlowDB:
        def execute(self, *args, **kwargs):
            time.sleep(0.2)
            return None

    def _override():
        yield SlowDB()

    fastapi_app.dependency_overrides[get_db] = _override
    try:
        with TestClient(fastapi_app) as test_client:
            resp = test_client.get("/health/ready")
    finally:
        fastapi_app.dependency_overrides.clear()

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["components"]["database"] == {
        "status": "unhealthy",
        "reason": "timeout",
    }


def test_webhook_worker_health_detects_expired_lease_and_stale_heartbeat(
    client: TestClient,
    db_session,
):
    for job_name in TRACKED_JOB_NAMES:
        _seed_healthy_job_run(db_session, job_name, status="succeeded")

    # 1. Expired lease in DB marks webhook_worker degraded -> overall degraded
    expired_evt = PaymentWebhookEvent(
        event_id="evt_health_expired_1",
        event_type="payment.captured",
        payload={"event": "payment.captured"},
        status="processing",
        attempt_count=0,
        locked_until=datetime.now(timezone.utc) - timedelta(seconds=30),
        received_at=datetime.now(timezone.utc) - timedelta(minutes=2),
    )
    db_session.add(expired_evt)
    db_session.commit()

    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["components"]["webhook_worker"]["status"] == "degraded"
    assert body["components"]["webhook_worker"]["expired_leases"] == 1

    # Clear expired lease -> back to healthy
    expired_evt.status = "processed"
    expired_evt.locked_until = None
    db_session.commit()
    assert client.get("/health").json()["components"]["webhook_worker"]["status"] == "healthy"

    # 2. Stale DB job run marks webhook_worker degraded (independent of in-memory dict)
    stale_run = (
        db_session.query(WorkerJobRun)
        .filter(WorkerJobRun.job_name == "webhook_worker")
        .first()
    )
    stale_run.heartbeat_at = datetime.now(timezone.utc) - timedelta(
        seconds=settings.HEALTH_WORKER_HEARTBEAT_TTL_SECONDS + 30
    )
    stale_run.completed_at = stale_run.heartbeat_at
    db_session.commit()

    stale_resp = client.get("/health").json()
    assert stale_resp["status"] == "degraded"
    assert stale_resp["components"]["webhook_worker"]["status"] == "degraded"
    assert stale_resp["components"]["webhook_worker"]["reason"] == "stale_execution"


def test_reconciliation_worker_health_detects_stale_or_failed_heartbeat(
    client: TestClient,
    db_session,
):
    for job_name in TRACKED_JOB_NAMES:
        _seed_healthy_job_run(db_session, job_name, status="succeeded")

    healthy_body = client.get("/health").json()
    assert healthy_body["components"]["reconciliation_worker"]["status"] == "healthy"

    # Failed DB run marks reconciliation_worker degraded
    _seed_healthy_job_run(db_session, "reconciliation_worker", status="failed", heartbeat_age_seconds=1)
    failed_body = client.get("/health").json()
    assert failed_body["status"] == "degraded"
    assert failed_body["components"]["reconciliation_worker"]["status"] == "degraded"

    # Stale succeeded DB run marks reconciliation_worker degraded
    db_session.query(WorkerJobRun).filter(
        WorkerJobRun.job_name == "reconciliation_worker"
    ).delete()
    db_session.commit()
    _seed_healthy_job_run(
        db_session,
        "reconciliation_worker",
        status="succeeded",
        heartbeat_age_seconds=settings.HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS + 60,
    )
    stale_body = client.get("/health").json()
    assert stale_body["status"] == "degraded"
    assert stale_body["components"]["reconciliation_worker"]["status"] == "degraded"

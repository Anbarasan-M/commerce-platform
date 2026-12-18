from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
import pytest

from app.models.business_membership import BusinessMembership
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.reconciliation_log import ReconciliationLog
from app.models.worker_job_run import WorkerJobRun
from app.services.job_monitoring_service import (
    get_recent_job_failures,
    get_reconciliation_monitoring_stats,
    get_webhook_monitoring_stats,
    get_worker_execution_status,
    prune_old_job_runs,
)
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.services.reconciliation_worker import run_reconciliation_cycle


def test_monitoring_endpoints_require_owner_or_admin_authorization(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_user(email="mon_owner@example.com")
    staff = create_user(email="mon_staff@example.com")
    admin = create_marketplace_admin(email="mon_admin@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    db_session.add(
        BusinessMembership(
            user_id=staff.id, business_id=biz.id, role="staff", status="active"
        )
    )
    db_session.commit()

    endpoints = (
        "/monitoring/webhooks",
        "/monitoring/reconciliation",
        "/monitoring/workers",
        "/monitoring/failures",
    )

    for path in endpoints:
        assert client.get(path).status_code == 401
        assert client.get(path, headers=auth_headers(staff)).status_code == 403
        assert client.get(path, headers=auth_headers(owner)).status_code == 403
        assert client.get(path, headers=auth_headers(admin)).status_code == 200


def test_webhook_monitoring_tracks_retries_expired_leases_exhausted_and_duration(
    client: TestClient,
    db_session,
    monkeypatch,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_marketplace_admin(email="mon_wh@example.com")
    now = datetime.now(timezone.utc)

    # Seed events across all states
    db_session.add_all(
        [
            PaymentWebhookEvent(
                event_id="evt_mon_ok",
                event_type="order.paid",
                payload={"event": "order.paid", "secret_token": "should_not_leak"},
                status="pending",
                attempt_count=0,
                received_at=now - timedelta(seconds=10),
            ),
            PaymentWebhookEvent(
                event_id="evt_mon_retry",
                event_type="payment.captured",
                payload={"event": "payment.captured"},
                status="failed",
                attempt_count=2,
                processing_error="Temporary timeout",
                next_retry_at=now + timedelta(minutes=5),
                received_at=now - timedelta(minutes=2),
            ),
            PaymentWebhookEvent(
                event_id="evt_mon_exhausted",
                event_type="payment.captured",
                payload={"event": "payment.captured"},
                status="failed",
                attempt_count=5,
                processing_error="Permanent failure",
                next_retry_at=None,
                received_at=now - timedelta(minutes=10),
            ),
            PaymentWebhookEvent(
                event_id="evt_mon_active_proc",
                event_type="payment.captured",
                payload={"event": "payment.captured"},
                status="processing",
                attempt_count=0,
                locked_until=now + timedelta(minutes=4),
                lease_token="worker-live",
                received_at=now - timedelta(seconds=30),
            ),
            PaymentWebhookEvent(
                event_id="evt_mon_expired_proc",
                event_type="payment.captured",
                payload={"event": "payment.captured"},
                status="processing",
                attempt_count=0,
                locked_until=now - timedelta(seconds=30),
                lease_token="worker-crashed",
                received_at=now - timedelta(minutes=5),
            ),
        ]
    )
    db_session.commit()

    # Check queue stats before worker runs (sees expired lease, active processing, retry, exhausted)
    pre_stats = get_webhook_monitoring_stats(db_session)
    assert pre_stats["total_events"] == 5
    assert pre_stats["waiting_for_retry"] == 1
    assert pre_stats["exhausted_retries"] == 1
    assert pre_stats["currently_processing"] == 1
    assert pre_stats["expired_leases"] == 1
    assert pre_stats["pending_events"] == 1

    # Process the pending + expired-lease events
    def _mock_process(db, event_id, payload):
        if event_id == "evt_mon_ok":
            return {"status": "ignored"}
        return {"status": "processed"}

    monkeypatch.setattr(
        "app.services.payment_webhook_worker.process_razorpay_webhook_event",
        _mock_process,
    )
    counts = process_pending_webhook_events(db_session, worker_id="mon-worker-1")
    assert counts["claimed"] == 2

    resp = client.get("/monitoring/webhooks", headers=auth_headers(owner))
    assert resp.status_code == 200
    stats = resp.json()
    assert stats["processed_events"] == 1
    assert stats["ignored_events"] == 1
    assert stats["expired_leases"] == 0
    assert stats["last_duration_ms"] is not None
    assert stats["avg_duration_ms"] is not None

    # Failures endpoint must never expose raw webhook payload
    fail_resp = client.get("/monitoring/failures", headers=auth_headers(owner))
    assert fail_resp.status_code == 200
    assert "should_not_leak" not in fail_resp.text
    assert len(fail_resp.json()["webhook_failures"]) == 2


def test_reconciliation_monitoring_and_worker_crash_tracking(
    client: TestClient,
    db_session,
    monkeypatch,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_marketplace_admin(email="mon_recon@example.com")
    owner_headers = auth_headers(owner)
    now = datetime.now(timezone.utc)

    db_session.add_all(
        [
            ReconciliationLog(
                entity_type="payment",
                entity_id=uuid.uuid4(),
                provider="razorpay",
                local_status_before="pending",
                gateway_status="captured",
                local_status_after="captured",
                outcome="reconciled",
            ),
            ReconciliationLog(
                entity_type="payment",
                entity_id=uuid.uuid4(),
                provider="razorpay",
                local_status_before="captured",
                gateway_status="captured",
                local_status_after="captured",
                outcome="unchanged",
            ),
            ReconciliationLog(
                entity_type="refund",
                entity_id=uuid.uuid4(),
                provider="razorpay",
                local_status_before="failed",
                gateway_status="processed",
                local_status_after="failed",
                outcome="mismatch",
            ),
            ReconciliationLog(
                entity_type="refund",
                entity_id=uuid.uuid4(),
                provider="razorpay",
                local_status_before="processing",
                gateway_status=None,
                local_status_after="processing",
                outcome="failed",
                error_message="Gateway timeout",
            ),
        ]
    )

    # Simulate a crashed worker run whose lease expired
    db_session.add(
        WorkerJobRun(
            job_name="reconciliation_worker",
            worker_id="crashed-recon-pid-1",
            correlation_id="recon-dead1",
            status="running",
            started_at=now - timedelta(minutes=20),
            heartbeat_at=now - timedelta(minutes=20),
            lease_expires_at=now - timedelta(minutes=10),
        )
    )
    db_session.commit()

    # Worker status detects the crashed run and increments consecutive_failures
    workers_resp = client.get("/monitoring/workers", headers=owner_headers)
    assert workers_resp.status_code == 200
    recon_status = workers_resp.json()["workers"]["reconciliation_worker"]
    assert recon_status["current_status"] == "crashed"
    assert recon_status["consecutive_failures"] == 1
    assert recon_status["last_failed_execution_at"] is not None

    from tests.conftest import TestingSessionLocal

    # Now run a successful reconciliation cycle -> resets consecutive_failures to 0
    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        lambda db, **kwargs: {
            "payments": {"checked": 2, "reconciled": 1, "unchanged": 1, "mismatch": 0, "failed": 0},
            "refunds": {"checked": 2, "reconciled": 0, "unchanged": 0, "mismatch": 1, "failed": 1},
        },
    )
    run_reconciliation_cycle(session_factory=TestingSessionLocal, lock_id=998877)

    recon_resp = client.get("/monitoring/reconciliation", headers=owner_headers)
    assert recon_resp.status_code == 200
    rstats = recon_resp.json()
    assert rstats["payment_attempts"] == 2
    assert rstats["refund_attempts"] == 2
    assert rstats["successful_reconciliations"] == 1
    assert rstats["unchanged_records"] == 1
    assert rstats["mismatches"] == 1
    assert rstats["failed_reconciliations"] == 1
    assert rstats["last_successful_execution_at"] is not None
    assert rstats["last_duration_ms"] is not None

    # Failed cycle increments consecutive_failures
    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        lambda db, **kwargs: (_ for _ in ()).throw(RuntimeError("DB timeout")),
    )
    with pytest.raises(RuntimeError, match="DB timeout"):
        run_reconciliation_cycle(session_factory=TestingSessionLocal, lock_id=998878)

    wstats_after_fail = get_worker_execution_status(db_session)["workers"][
        "reconciliation_worker"
    ]
    assert wstats_after_fail["current_status"] == "failed"
    assert wstats_after_fail["consecutive_failures"] == 1


def test_multi_worker_tracking_and_retention_pruning(db_session, monkeypatch):
    monkeypatch.setattr(
        "app.services.payment_webhook_worker.process_razorpay_webhook_event",
        lambda db, event_id, payload: {"status": "ignored"},
    )

    # Two distinct workers process separate events
    db_session.add_all(
        [
            PaymentWebhookEvent(
                event_id="evt_multi_1",
                event_type="order.paid",
                payload={"event": "order.paid"},
                status="pending",
                attempt_count=0,
            ),
            PaymentWebhookEvent(
                event_id="evt_multi_2",
                event_type="order.paid",
                payload={"event": "order.paid"},
                status="pending",
                attempt_count=0,
            ),
        ]
    )
    db_session.commit()

    process_pending_webhook_events(db_session, batch_size=1, worker_id="worker-node-a")
    process_pending_webhook_events(db_session, batch_size=1, worker_id="worker-node-b")

    runs = db_session.query(WorkerJobRun).filter(
        WorkerJobRun.job_name == "webhook_worker"
    ).all()
    assert {r.worker_id for r in runs} == {"worker-node-a", "worker-node-b"}
    assert all(r.status == "succeeded" for r in runs)

    # Retention pruning deletes old finished runs and keeps recent ones
    old_run = WorkerJobRun(
        job_name="webhook_worker",
        worker_id="old-worker",
        status="succeeded",
        started_at=datetime.now(timezone.utc) - timedelta(days=45),
        completed_at=datetime.now(timezone.utc) - timedelta(days=45),
        heartbeat_at=datetime.now(timezone.utc) - timedelta(days=45),
        lease_expires_at=datetime.now(timezone.utc) - timedelta(days=45),
    )
    db_session.add(old_run)
    db_session.commit()

    deleted = prune_old_job_runs(db_session, retention_days=30)
    assert deleted == 1

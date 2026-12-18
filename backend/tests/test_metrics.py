import asyncio
from datetime import datetime, timezone
import uuid

from fastapi.testclient import TestClient
import httpx
from sqlalchemy.exc import OperationalError

from app.core.metrics import (
    checkout_failures_total,
    db_checkout_timeouts_total,
    http_errors_total,
    http_request_duration_seconds,
    http_requests_total,
    orders_created_total,
    payments_captured_total,
    reconciliation_cycle_duration_seconds,
    refunds_processed_total,
    sample_db_pool_metrics,
    webhook_batch_duration_seconds,
    worker_execution_failures_total,
)
from app.main import app as fastapi_app
from app.models.business_membership import BusinessMembership
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.reconciliation_log import ReconciliationLog
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.services.reconciliation_worker import run_reconciliation_cycle


def test_metrics_endpoint_requires_owner_or_admin_authorization(
    client: TestClient,
    db_session,
    create_user,
    create_business_with_membership,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_user(email="metrics_owner@example.com")
    staff = create_user(email="metrics_staff@example.com")
    admin = create_marketplace_admin(email="metrics_admin@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    db_session.add(
        BusinessMembership(
            user_id=staff.id, business_id=biz.id, role="staff", status="active"
        )
    )
    db_session.commit()

    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=auth_headers(staff)).status_code == 403
    assert client.get("/metrics", headers=auth_headers(owner)).status_code == 403

    resp = client.get("/metrics", headers=auth_headers(admin))
    assert resp.status_code == 200
    assert "text/plain" in resp.headers.get("content-type", "")
    assert "# TYPE http_requests_total counter" in resp.text


def test_http_request_duration_and_error_metrics(
    client: TestClient,
    create_user,
    create_business_with_membership,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_user(email="http_metrics@example.com")
    admin = create_marketplace_admin(email="http_metrics_admin@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")
    headers = auth_headers(admin)

    # 200 request on /health/live
    assert client.get("/health/live").status_code == 200
    # 404 unmatched route (uses bounded "unmatched" path label)
    assert client.get(f"/no-such-route-{uuid.uuid4()}").status_code == 404
    # 403 error on /businesses/{business_id}
    outsider = create_user(email="http_outsider@example.com")
    assert (
        client.get(
            f"/businesses/{biz.id}", headers=auth_headers(outsider)
        ).status_code
        == 403
    )

    assert (
        http_requests_total.get(method="GET", path="/health/live", status_code="200")
        == 1.0
    )
    assert (
        http_request_duration_seconds.get_count(method="GET", path="/health/live") == 1
    )
    assert (
        http_errors_total.get(method="GET", path="unmatched", status_class="4xx")
        == 1.0
    )
    assert (
        http_errors_total.get(
            method="GET", path="/businesses/{business_id}", status_class="4xx"
        )
        == 1.0
    )

    metrics_text = client.get("/metrics", headers=headers).text
    assert 'path="/businesses/{business_id}"' in metrics_text
    # Ensure UUIDs / business_ids / emails never appear in metric labels
    assert str(biz.id) not in metrics_text
    assert "http_metrics@example.com" not in metrics_text


def test_database_pool_and_timeout_metrics(
    client: TestClient,
    db_session,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_marketplace_admin(email="db_metrics@example.com")

    pool_snapshot = sample_db_pool_metrics(db_session.get_bind())
    assert set(pool_snapshot.keys()) == {
        "pool_size",
        "checked_out",
        "checked_in",
        "overflow",
    }

    # Trigger an OperationalError via temp route to verify db_checkout_timeouts_total
    from fastapi import APIRouter

    temp_router = APIRouter()

    @temp_router.get("/__test_db_timeout_metric")
    def _db_timeout():
        raise OperationalError("SELECT 1", {}, Exception("timeout"))

    fastapi_app.include_router(temp_router)
    try:
        assert client.get("/__test_db_timeout_metric").status_code == 503
        assert db_checkout_timeouts_total.get() == 1.0
    finally:
        fastapi_app.router.routes[:] = [
            r
            for r in fastapi_app.router.routes
            if getattr(r, "path", None) != "/__test_db_timeout_metric"
        ]

    metrics_text = client.get("/metrics", headers=auth_headers(owner)).text
    assert "db_pool_size " in metrics_text
    assert "db_pool_checked_out " in metrics_text
    assert "db_checkout_timeouts_total 1.0" in metrics_text


def test_webhook_reconciliation_and_business_metrics(
    client: TestClient,
    db_session,
    monkeypatch,
    create_marketplace_admin,
    auth_headers,
):
    owner = create_marketplace_admin(email="worker_metrics@example.com")

    db_session.add(
        PaymentWebhookEvent(
            event_id="evt_metric_1",
            event_type="order.paid",
            payload={"event": "order.paid"},
            status="pending",
            attempt_count=0,
        )
    )
    db_session.add(
        ReconciliationLog(
            entity_type="payment",
            entity_id=uuid.uuid4(),
            provider="razorpay",
            local_status_before="pending",
            gateway_status="captured",
            local_status_after="captured",
            outcome="reconciled",
        )
    )
    db_session.commit()

    monkeypatch.setattr(
        "app.services.payment_webhook_worker.process_razorpay_webhook_event",
        lambda db, event_id, payload: {"status": "processed"},
    )
    process_pending_webhook_events(db_session, worker_id="metric-wh-worker")
    assert webhook_batch_duration_seconds.get_count() == 1

    from tests.conftest import TestingSessionLocal

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        lambda db, **kwargs: {
            "payments": {"checked": 1, "reconciled": 1, "unchanged": 0, "mismatch": 0, "failed": 0},
            "refunds": {"checked": 0, "reconciled": 0, "unchanged": 0, "mismatch": 0, "failed": 0},
        },
    )
    run_reconciliation_cycle(session_factory=TestingSessionLocal, lock_id=997766)
    assert reconciliation_cycle_duration_seconds.get_count() == 1

    orders_created_total.inc()
    checkout_failures_total.inc()
    payments_captured_total.inc()
    refunds_processed_total.inc()
    worker_execution_failures_total.inc(job_name="webhook_worker")

    metrics_text = client.get("/metrics", headers=auth_headers(owner)).text
    assert 'webhook_events_total{status="processed"} 1.0' in metrics_text
    assert 'reconciliation_records_total{metric="payment_attempts"} 1.0' in metrics_text
    assert "orders_created_total 1.0" in metrics_text
    assert "checkout_failures_total 1.0" in metrics_text
    assert "payments_captured_total 1.0" in metrics_text
    assert "refunds_processed_total 1.0" in metrics_text
    assert 'worker_execution_failures_total{job_name="webhook_worker"} 1.0' in metrics_text


def test_concurrent_requests_increment_metrics_accurately():
    async def _run():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as ac:
            responses = await asyncio.gather(
                *[ac.get("/health/live") for _ in range(20)]
            )
            return responses

    responses = asyncio.run(_run())
    assert all(r.status_code == 200 for r in responses)
    assert (
        http_requests_total.get(method="GET", path="/health/live", status_code="200")
        == 20.0
    )
    assert (
        http_request_duration_seconds.get_count(method="GET", path="/health/live")
        == 20
    )

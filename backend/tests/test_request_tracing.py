import asyncio
import logging

from fastapi import APIRouter
from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.logging import get_request_id, resolve_request_id
from app.main import app as fastapi_app
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.services.payment_webhook_worker import process_pending_webhook_events
from app.services.reconciliation_worker import run_reconciliation_cycle


def test_request_id_generation_and_invalid_header_rejection(client: TestClient):
    # Missing header -> fresh 32-char UUID hex
    resp_missing = client.get("/health")
    assert resp_missing.status_code == 200
    generated = resp_missing.headers.get("X-Request-ID")
    assert generated and len(generated) == 32

    # Invalid headers (newline injection, spaces, oversized) -> replaced with fresh UUID
    for bad_header in ("bad\ninjection", "has space", "x" * 65):
        resolved = resolve_request_id(bad_header)
        assert resolved != bad_header
        assert len(resolved) == 32

        resp = client.get("/health", headers={"X-Request-ID": bad_header})
        assert resp.status_code == 200
        returned = resp.headers.get("X-Request-ID")
        assert returned != bad_header
        assert len(returned) == 32


def test_incoming_request_id_preserved_across_logs_and_service_calls(
    client: TestClient,
    create_user,
    caplog,
):
    create_user(email="trace_login@example.com", password="ValidPassword1!")

    with caplog.at_level(logging.INFO):
        resp = client.post(
            "/auth/login",
            json={"email": "trace_login@example.com", "password": "ValidPassword1!"},
            headers={"X-Request-ID": "req-client-42_ok.1"},
        )

    assert resp.status_code == 200
    assert resp.headers.get("X-Request-ID") == "req-client-42_ok.1"

    auth_records = [
        r for r in caplog.records if r.name == "app.services.auth_service"
    ]
    access_records = [
        r
        for r in caplog.records
        if r.name == "app.main" and "HTTP POST /auth/login -> 200" in r.getMessage()
    ]
    assert len(auth_records) >= 1
    assert all(
        getattr(r, "request_id", None) == "req-client-42_ok.1" for r in auth_records
    )
    assert len(access_records) == 1
    assert getattr(access_records[0], "request_id", None) == "req-client-42_ok.1"
    assert getattr(access_records[0], "duration_ms", None) is not None
    assert get_request_id() is None


def test_exception_handling_preserves_request_context_and_resets_afterwards(
    client: TestClient,
    monkeypatch,
    caplog,
):
    # Trigger an unhandled exception inside a route handler via TestClient(raise_server_exceptions=False)
    # by monkeypatching health_check or adding a temporary route.
    temp_router = APIRouter()

    @temp_router.get("/__test_tracing_error")
    def _boom():
        logging.getLogger("app.test_route").info("inside route before crash")
        raise RuntimeError("boom inside route")

    fastapi_app.include_router(temp_router)
    try:
        with TestClient(fastapi_app, raise_server_exceptions=False) as err_client:
            with caplog.at_level(logging.INFO):
                resp = err_client.get(
                    "/__test_tracing_error",
                    headers={"X-Request-ID": "req-err-99"},
                )
        assert resp.status_code == 500
        route_logs = [r for r in caplog.records if r.name == "app.test_route"]
        err_logs = [
            r
            for r in caplog.records
            if r.name == "app.main" and "HTTP request failed" in r.getMessage()
        ]
        assert len(route_logs) == 1
        assert getattr(route_logs[0], "request_id", None) == "req-err-99"
        assert len(err_logs) == 1
        assert getattr(err_logs[0], "request_id", None) == "req-err-99"
        assert err_logs[0].exc_info is not None
        assert get_request_id() is None
    finally:
        fastapi_app.router.routes[:] = [
            r
            for r in fastapi_app.router.routes
            if getattr(r, "path", None) != "/__test_tracing_error"
        ]


def test_concurrent_requests_do_not_leak_request_context(caplog):
    temp_router = APIRouter()

    @temp_router.get("/__test_concurrent_trace/{tag}")
    async def _slow(tag: str):
        await asyncio.sleep(0.03 if tag == "a" else 0.01)
        ctx_id = get_request_id()
        logging.getLogger("app.concurrent_test").info("handled %s", tag)
        return {"tag": tag, "ctx_id": ctx_id}

    fastapi_app.include_router(temp_router)

    async def _run():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as ac:
            resp_a, resp_b = await asyncio.gather(
                ac.get("/__test_concurrent_trace/a", headers={"X-Request-ID": "req-A"}),
                ac.get("/__test_concurrent_trace/b", headers={"X-Request-ID": "req-B"}),
            )
            return resp_a, resp_b

    try:
        with caplog.at_level(logging.INFO, logger="app.concurrent_test"):
            resp_a, resp_b = asyncio.run(_run())

        assert resp_a.json() == {"tag": "a", "ctx_id": "req-A"}
        assert resp_a.headers.get("X-Request-ID") == "req-A"
        assert resp_b.json() == {"tag": "b", "ctx_id": "req-B"}
        assert resp_b.headers.get("X-Request-ID") == "req-B"

        by_msg = {r.getMessage(): getattr(r, "request_id", None) for r in caplog.records}
        assert by_msg["handled a"] == "req-A"
        assert by_msg["handled b"] == "req-B"
        assert get_request_id() is None
    finally:
        fastapi_app.router.routes[:] = [
            r
            for r in fastapi_app.router.routes
            if getattr(r, "path", None) != "/__test_concurrent_trace/{tag}"
        ]


def test_background_jobs_bind_traceable_correlation_ids(
    db_session,
    monkeypatch,
    caplog,
):
    # 1. Webhook worker binds wh-<event_id>
    evt = PaymentWebhookEvent(
        event_id="evt_trace_wh_1",
        event_type="order.paid",
        payload={"event": "order.paid"},
        status="pending",
        attempt_count=0,
    )
    db_session.add(evt)
    db_session.commit()

    def _spy_wh(db, event_id, payload):
        logging.getLogger("app.wh_inner").info("inside webhook handler")
        return {"status": "ignored"}

    monkeypatch.setattr(
        "app.services.payment_webhook_worker.process_razorpay_webhook_event",
        _spy_wh,
    )

    with caplog.at_level(logging.INFO, logger="app.wh_inner"):
        process_pending_webhook_events(db_session)

    wh_records = [r for r in caplog.records if r.name == "app.wh_inner"]
    assert len(wh_records) == 1
    assert getattr(wh_records[0], "request_id", None) == "wh-evt_trace_wh_1"
    assert get_request_id() is None

    # 2. Reconciliation worker binds recon-<hex>
    class DummyDB:
        def rollback(self):
            pass

        def close(self):
            pass

    def _spy_recon(db, **kwargs):
        logging.getLogger("app.recon_inner").info("inside recon cycle")
        return {"payments": {"checked": 0}, "refunds": {"checked": 0}}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        _spy_recon,
    )

    with caplog.at_level(logging.INFO, logger="app.recon_inner"):
        run_reconciliation_cycle(session_factory=DummyDB, lock_id=999123)

    recon_records = [r for r in caplog.records if r.name == "app.recon_inner"]
    assert len(recon_records) == 1
    recon_req_id = getattr(recon_records[0], "request_id", "")
    assert recon_req_id.startswith("recon-")
    assert get_request_id() is None


def test_access_logs_do_not_leak_authorization_or_passwords(
    client: TestClient,
    create_user,
    auth_headers,
    caplog,
):
    user = create_user(email="no_leak@example.com", password="SuperSecretPassword1!")
    headers = auth_headers(user)
    headers["X-Request-ID"] = "req-noleak-1"
    bearer_token = headers["Authorization"]

    with caplog.at_level(logging.INFO):
        login_resp = client.post(
            "/auth/login",
            json={"email": "no_leak@example.com", "password": "SuperSecretPassword1!"},
            headers={"X-Request-ID": "req-noleak-login"},
        )
        assert login_resp.status_code == 200

        me_resp = client.get("/auth/me", headers=headers)
        assert me_resp.status_code == 200

    for record in caplog.records:
        msg = record.getMessage()
        assert "SuperSecretPassword1!" not in msg
        assert bearer_token not in msg

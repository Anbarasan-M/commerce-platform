import json
import logging
from pathlib import Path
import uuid

from fastapi.testclient import TestClient

from app.core.logging import (
    JsonFormatter,
    RequestContextFilter,
    SensitiveDataFilter,
    configure_logging,
    reset_request_id,
    set_request_id,
)


def test_json_formatter_and_sensitive_data_redaction():
    token = set_request_id("req-json-1")
    try:
        record = logging.LogRecord(
            name="app.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=10,
            msg="Order event %s",
            args=("created",),
            exc_info=None,
        )
        record.order_id = "ord_123"
        record.password = "PlainPassword1!"
        record.token = "jwt_secret_token"
        record.customer_email = "alice@example.com"
        record.customer_phone = "+919876543210"
        record.razorpay_key_secret = "rzp_secret_123"
        record.nested = {"razorpay_signature": "sig_abc", "status": "ok"}

        assert RequestContextFilter().filter(record) is True
        assert SensitiveDataFilter().filter(record) is True

        rendered = JsonFormatter().format(record)
        parsed = json.loads(rendered)

        assert parsed["level"] == "INFO"
        assert parsed["logger"] == "app.test"
        assert parsed["message"] == "Order event created"
        assert parsed["request_id"] == "req-json-1"
        assert parsed["order_id"] == "ord_123"
        assert parsed["password"] == "[REDACTED]"
        assert parsed["token"] == "[REDACTED]"
        assert parsed["customer_email"] == "[REDACTED]"
        assert parsed["customer_phone"] == "[REDACTED]"
        assert parsed["razorpay_key_secret"] == "[REDACTED]"
        assert parsed["nested"]["razorpay_signature"] == "[REDACTED]"
        assert parsed["nested"]["status"] == "ok"
    finally:
        reset_request_id(token)


def test_request_logging_middleware_propagates_and_generates_request_id(
    client: TestClient,
    caplog,
):
    with caplog.at_level(logging.INFO, logger="app.main"):
        resp = client.get("/health", headers={"X-Request-ID": "req-trace-123"})

    assert resp.status_code == 200
    assert resp.headers.get("X-Request-ID") == "req-trace-123"
    assert any(
        "HTTP GET /health -> 200" in rec.getMessage()
        and getattr(rec, "request_id", None) == "req-trace-123"
        for rec in caplog.records
    )

    resp_auto = client.get("/health")
    assert resp_auto.status_code == 200
    auto_id = resp_auto.headers.get("X-Request-ID")
    assert auto_id and len(auto_id) == 32


def test_refund_api_logs_exception_on_502_gateway_failure(
    client: TestClient,
    monkeypatch,
    caplog,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    owner = create_user(email="log_refund@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")

    def boom(**kwargs):
        raise RuntimeError("Razorpay 504 gateway timeout")

    monkeypatch.setattr("app.api.refunds.submit_refund_to_razorpay", boom)

    with caplog.at_level(logging.ERROR, logger="app.api.refunds"):
        resp = client.post(
            f"/businesses/{biz.id}/refunds/{uuid.uuid4()}/submit",
            headers=auth_headers(owner),
        )

    assert resp.status_code == 502
    assert any(
        "Refund submission failed" in rec.getMessage() and rec.exc_info is not None
        for rec in caplog.records
    )


def test_configure_logging_supports_text_and_json_formats():
    configure_logging(level="INFO", log_format="json")
    assert logging.getLogger().level == logging.INFO
    configure_logging(level="WARNING", log_format="text")
    assert logging.getLogger().level == logging.WARNING
    configure_logging(level="INFO", log_format="json")


def test_no_print_statements_in_app_package():
    app_dir = Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for py_file in app_dir.rglob("*.py"):
        if "__pycache__" in py_file.parts:
            continue
        content = py_file.read_text(encoding="utf-8")
        if "print(" in content:
            offenders.append(str(py_file))
    assert offenders == []

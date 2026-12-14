import logging
import uuid

from fastapi import APIRouter
from fastapi.testclient import TestClient
import razorpay.errors
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.error_handling import ExternalServiceError
from app.main import app as fastapi_app


def _with_temp_route(path: str, handler_fn, *, methods: list[str] = ["GET"]):
    router = APIRouter()
    router.add_api_route(path, handler_fn, methods=methods)
    fastapi_app.include_router(router)
    return path


def _remove_temp_route(path: str):
    fastapi_app.router.routes[:] = [
        r for r in fastapi_app.router.routes if getattr(r, "path", None) != path
    ]


def test_authentication_and_authorization_error_classification_and_contracts(
    client: TestClient,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    # 401 Authentication error preserves detail + WWW-Authenticate + structured fields
    resp_401 = client.get("/auth/me", headers={"X-Request-ID": "req-auth-401"})
    assert resp_401.status_code == 401
    assert resp_401.headers.get("X-Request-ID") == "req-auth-401"
    assert "www-authenticate" in {k.lower() for k in resp_401.headers.keys()}
    body_401 = resp_401.json()
    assert body_401["detail"]
    assert body_401["error"] == "authentication_error"
    assert body_401["error_code"] == "AUTHENTICATION_ERROR"
    assert body_401["request_id"] == "req-auth-401"

    # 403 Authorization error
    owner = create_user(email="err_owner@example.com")
    outsider = create_user(email="err_outsider@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")

    resp_403 = client.get(
        f"/businesses/{biz.id}",
        headers={**auth_headers(outsider), "X-Request-ID": "req-authz-403"},
    )
    assert resp_403.status_code == 403
    assert resp_403.headers.get("X-Request-ID") == "req-authz-403"
    body_403 = resp_403.json()
    assert body_403["detail"] == "You don't have access to this business"
    assert body_403["error"] == "authorization_error"
    assert body_403["error_code"] == "AUTHORIZATION_ERROR"
    assert body_403["request_id"] == "req-authz-403"


def test_http_404_and_validation_422_error_responses(client: TestClient):
    resp_404 = client.get(
        "/nonexistent-route-xyz", headers={"X-Request-ID": "req-404"}
    )
    assert resp_404.status_code == 404
    body_404 = resp_404.json()
    assert body_404["detail"] == "Not Found"
    assert body_404["error"] == "business_logic_error"
    assert body_404["error_code"] == "RESOURCE_NOT_FOUND"
    assert body_404["request_id"] == "req-404"

    resp_422 = client.post(
        "/auth/login",
        json={"email": "not-an-email"},
        headers={"X-Request-ID": "req-422"},
    )
    assert resp_422.status_code == 422
    body_422 = resp_422.json()
    assert isinstance(body_422["detail"], list)
    assert body_422["error"] == "validation_error"
    assert body_422["error_code"] == "VALIDATION_ERROR"
    assert body_422["message"] == "Request validation failed"
    assert body_422["request_id"] == "req-422"


def test_database_exceptions_hide_sql_and_credentials(caplog):
    path_op = _with_temp_route(
        "/__test_db_op_err",
        lambda: (_ for _ in ()).throw(
            OperationalError(
                "SELECT * FROM users WHERE secret='abc'",
                {},
                Exception("FATAL: password=db_secret_pwd connection refused"),
            )
        ),
    )
    path_int = _with_temp_route(
        "/__test_db_int_err",
        lambda: (_ for _ in ()).throw(
            IntegrityError("INSERT INTO orders ...", {}, Exception("duplicate key"))
        ),
    )
    try:
        with TestClient(fastapi_app, raise_server_exceptions=False) as test_client:
            with caplog.at_level(logging.ERROR, logger="app.core.error_handling"):
                resp_op = test_client.get(
                    path_op, headers={"X-Request-ID": "req-db-503"}
                )
                resp_int = test_client.get(
                    path_int, headers={"X-Request-ID": "req-db-500"}
                )

        assert resp_op.status_code == 503
        body_op = resp_op.json()
        assert body_op["error"] == "database_error"
        assert body_op["error_code"] == "DATABASE_UNAVAILABLE"
        assert body_op["request_id"] == "req-db-503"
        assert "db_secret_pwd" not in resp_op.text
        assert "SELECT * FROM users" not in resp_op.text

        assert resp_int.status_code == 500
        body_int = resp_int.json()
        assert body_int["error"] == "database_error"
        assert body_int["error_code"] == "DATABASE_ERROR"
        assert body_int["request_id"] == "req-db-500"
        assert "INSERT INTO orders" not in resp_int.text

        db_logs = [
            r
            for r in caplog.records
            if r.name == "app.core.error_handling"
            and getattr(r, "error_category", None) == "database_error"
        ]
        assert len(db_logs) == 2
        assert all(r.exc_info is not None for r in db_logs)
    finally:
        _remove_temp_route(path_op)
        _remove_temp_route(path_int)


def test_external_service_errors_distinguishable_from_internal_errors(caplog):
    path_rzp = _with_temp_route(
        "/__test_rzp_err",
        lambda: (_ for _ in ()).throw(
            razorpay.errors.GatewayError("Razorpay upstream 504")
        ),
    )
    path_ext = _with_temp_route(
        "/__test_ext_err",
        lambda: (_ for _ in ()).throw(
            ExternalServiceError("Upstream timeout", service="razorpay", status_code=502)
        ),
    )
    path_500 = _with_temp_route(
        "/__test_internal_err",
        lambda: (_ for _ in ()).throw(
            RuntimeError("Internal secret detail should not leak")
        ),
    )
    try:
        with TestClient(fastapi_app, raise_server_exceptions=False) as test_client:
            with caplog.at_level(logging.ERROR, logger="app.core.error_handling"):
                resp_rzp = test_client.get(
                    path_rzp, headers={"X-Request-ID": "req-rzp-502"}
                )
                resp_ext = test_client.get(
                    path_ext, headers={"X-Request-ID": "req-ext-502"}
                )
                resp_500 = test_client.get(
                    path_500, headers={"X-Request-ID": "req-int-500"}
                )

        for resp, req_id in ((resp_rzp, "req-rzp-502"), (resp_ext, "req-ext-502")):
            assert resp.status_code == 502
            body = resp.json()
            assert body["error"] == "external_service_error"
            assert body["error_code"] == "EXTERNAL_SERVICE_ERROR"
            assert body["request_id"] == req_id
            assert "Razorpay upstream 504" not in resp.text

        assert resp_500.status_code == 500
        body_500 = resp_500.json()
        assert body_500["error"] == "internal_error"
        assert body_500["error_code"] == "INTERNAL_SERVER_ERROR"
        assert body_500["request_id"] == "req-int-500"
        assert "Internal secret detail" not in resp_500.text

        # Ensure no duplicate exception logs (exactly 1 error log per failed request)
        err_logs = [
            r
            for r in caplog.records
            if r.name == "app.core.error_handling" and r.levelno >= logging.ERROR
        ]
        assert len(err_logs) == 3
    finally:
        _remove_temp_route(path_rzp)
        _remove_temp_route(path_ext)
        _remove_temp_route(path_500)


def test_refund_submit_502_returns_external_service_error_shape(
    client: TestClient,
    monkeypatch,
    create_user,
    create_business_with_membership,
    auth_headers,
):
    owner = create_user(email="ext_refund@example.com")
    biz, _ = create_business_with_membership(user=owner, role="owner")

    monkeypatch.setattr(
        "app.api.refunds.submit_refund_to_razorpay",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("gateway down")),
    )

    resp = client.post(
        f"/businesses/{biz.id}/refunds/{uuid.uuid4()}/submit",
        headers={**auth_headers(owner), "X-Request-ID": "req-refund-502"},
    )
    assert resp.status_code == 502
    body = resp.json()
    assert (
        body["detail"]
        == "Unable to confirm refund submission. Check refund status before retrying."
    )
    assert body["error"] == "external_service_error"
    assert body["error_code"] == "EXTERNAL_SERVICE_ERROR"
    assert body["request_id"] == "req-refund-502"

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import razorpay.errors
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError as SATimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_request_id, resolve_request_id
from app.core.metrics import db_checkout_timeouts_total

logger = logging.getLogger(__name__)


class ExternalServiceError(Exception):
    """Raised when an upstream external dependency (e.g. Razorpay) fails."""

    def __init__(
        self,
        message: str = "External service unavailable",
        *,
        service: str = "external",
        status_code: int = 502,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.service = service
        self.status_code = status_code


def _classify_http_status(status_code: int) -> tuple[str, str]:
    if status_code == 401:
        return "authentication_error", "AUTHENTICATION_ERROR"
    if status_code == 403:
        return "authorization_error", "AUTHORIZATION_ERROR"
    if status_code == 422:
        return "validation_error", "VALIDATION_ERROR"
    if status_code == 404:
        return "business_logic_error", "RESOURCE_NOT_FOUND"
    if status_code == 409:
        return "business_logic_error", "CONFLICT"
    if status_code == 410:
        return "business_logic_error", "RESOURCE_GONE"
    if status_code == 429:
        return "business_logic_error", "RATE_LIMIT_EXCEEDED"
    if status_code in {502, 503, 504}:
        return "external_service_error", "EXTERNAL_SERVICE_ERROR"
    if 400 <= status_code < 500:
        return "business_logic_error", "BUSINESS_LOGIC_ERROR"
    return "internal_error", "INTERNAL_SERVER_ERROR"


def _active_request_id(request: Request) -> str:
    return get_request_id() or resolve_request_id(request.headers.get("X-Request-ID"))


def _build_error_payload(
    *,
    error: str,
    message: str,
    error_code: str,
    request_id: str,
    detail: Any = None,
) -> dict[str, Any]:
    return {
        "detail": message if detail is None else detail,
        "error": error,
        "message": message,
        "error_code": error_code,
        "request_id": request_id,
    }


def register_exception_handlers(app: FastAPI) -> None:
    """Register global, standardized exception handlers on the FastAPI app."""

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        request_id = _active_request_id(request)
        error_category, error_code = _classify_http_status(exc.status_code)
        message = (
            exc.detail
            if isinstance(exc.detail, str)
            else "Request could not be completed"
        )

        log_extra = {
            "http_method": request.method,
            "http_path": request.url.path,
            "status_code": exc.status_code,
            "error_category": error_category,
            "error_code": error_code,
        }
        if exc.status_code >= 500:
            logger.error(
                "HTTP %s error on %s %s: %s",
                exc.status_code,
                request.method,
                request.url.path,
                message,
                extra=log_extra,
            )
        else:
            logger.warning(
                "HTTP %s error on %s %s: %s",
                exc.status_code,
                request.method,
                request.url.path,
                message,
                extra=log_extra,
            )

        headers = dict(exc.headers) if exc.headers else {}
        headers["X-Request-ID"] = request_id

        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_payload(
                error=error_category,
                message=message,
                error_code=error_code,
                request_id=request_id,
                detail=exc.detail,
            ),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = _active_request_id(request)
        logger.warning(
            "Validation error on %s %s (%d field errors)",
            request.method,
            request.url.path,
            len(exc.errors()),
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "status_code": 422,
                "error_category": "validation_error",
                "error_code": "VALIDATION_ERROR",
            },
        )
        safe_errors = jsonable_encoder(exc.errors())
        return JSONResponse(
            status_code=422,
            content=_build_error_payload(
                error="validation_error",
                message="Request validation failed",
                error_code="VALIDATION_ERROR",
                request_id=request_id,
                detail=safe_errors,
            ),
            headers={"X-Request-ID": request_id},
        )

    @app.exception_handler(SQLAlchemyError)
    async def sqlalchemy_exception_handler(
        request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        request_id = _active_request_id(request)
        is_connectivity = isinstance(exc, (OperationalError, SATimeoutError))
        if is_connectivity:
            db_checkout_timeouts_total.inc()
        status_code = 503 if is_connectivity else 500
        error_code = "DATABASE_UNAVAILABLE" if is_connectivity else "DATABASE_ERROR"
        message = (
            "Database service is temporarily unavailable"
            if is_connectivity
            else "A database error occurred"
        )

        logger.exception(
            "Database error on %s %s",
            request.method,
            request.url.path,
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "status_code": status_code,
                "error_category": "database_error",
                "error_code": error_code,
            },
        )
        return JSONResponse(
            status_code=status_code,
            content=_build_error_payload(
                error="database_error",
                message=message,
                error_code=error_code,
                request_id=request_id,
            ),
            headers={"X-Request-ID": request_id},
        )

    @app.exception_handler(ExternalServiceError)
    @app.exception_handler(razorpay.errors.GatewayError)
    @app.exception_handler(razorpay.errors.ServerError)
    @app.exception_handler(razorpay.errors.BadRequestError)
    async def external_service_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        request_id = _active_request_id(request)
        status_code = getattr(exc, "status_code", 502)
        service_name = getattr(exc, "service", "razorpay")

        logger.exception(
            "External service failure (%s) on %s %s",
            service_name,
            request.method,
            request.url.path,
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "status_code": status_code,
                "error_category": "external_service_error",
                "error_code": "EXTERNAL_SERVICE_ERROR",
                "external_service": service_name,
            },
        )
        return JSONResponse(
            status_code=status_code,
            content=_build_error_payload(
                error="external_service_error",
                message="Upstream external service error",
                error_code="EXTERNAL_SERVICE_ERROR",
                request_id=request_id,
            ),
            headers={"X-Request-ID": request_id},
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        request_id = _active_request_id(request)
        logger.exception(
            "Unhandled internal error on %s %s",
            request.method,
            request.url.path,
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "status_code": 500,
                "error_category": "internal_error",
                "error_code": "INTERNAL_SERVER_ERROR",
            },
        )
        return JSONResponse(
            status_code=500,
            content=_build_error_payload(
                error="internal_error",
                message="An unexpected internal error occurred",
                error_code="INTERNAL_SERVER_ERROR",
                request_id=request_id,
            ),
            headers={"X-Request-ID": request_id},
        )

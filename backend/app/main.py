import logging
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.error_handling import register_exception_handlers
from app.core.logging import (
    configure_logging,
    reset_request_id,
    resolve_request_id,
    set_request_id,
)
from app.api.auth import router as auth_router
from app.api.businesses import router as businesses_router
from app.api.stores import router as stores_router
from app.api.categories import router as categories_router
from app.api.products import router as products_router
from app.api.product_variants import router as product_variants_router
from app.api.inventory import router as inventory_router
from app.api.customers import router as customers_router
from app.api.carts import router as carts_router
from app.api import orders
from app.api.payments import router as payments_router
from app.api.payment_webhooks import router as payment_webhooks_router
from app.api.refunds import router as refunds_router
from app.api.shipments import router as shipments_router
from app.api.returns import router as returns_router
from app.api.health import router as health_router
from app.api.monitoring import router as monitoring_router

configure_logging()
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Commerce Platform API",
    description="Multi-tenant commerce SaaS platform",
    version="0.1.0",
)
register_exception_handlers(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Cart-Session",
        "X-Razorpay-Signature",
        "x-razorpay-event-id",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    request_id = resolve_request_id(request.headers.get("X-Request-ID"))
    token = set_request_id(request_id)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.exception(
            "HTTP request failed: %s %s",
            request.method,
            request.url.path,
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "duration_ms": duration_ms,
            },
        )
        raise
    else:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "HTTP %s %s -> %s (%.2fms)",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            extra={
                "http_method": request.method,
                "http_path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        reset_request_id(token)

app.include_router(shipments_router)
app.include_router(auth_router)
app.include_router(businesses_router)
app.include_router(stores_router)
app.include_router(categories_router)
app.include_router(products_router)
app.include_router(product_variants_router)
app.include_router(inventory_router)
app.include_router(customers_router)
app.include_router(carts_router)
app.include_router(orders.router)
app.include_router(payments_router)
app.include_router(payment_webhooks_router)
app.include_router(refunds_router)
app.include_router(returns_router)
app.include_router(health_router)
app.include_router(monitoring_router)

@app.get("/")
def root():
    return {
        "message": "Commerce Platform API is running"
    }
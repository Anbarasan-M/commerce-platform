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
from app.core.metrics import (
    http_errors_total,
    http_request_duration_seconds,
    http_requests_total,
)
from app.api.auth import router as auth_router
from app.api.admin_sellers import router as admin_sellers_router
from app.api.admin_categories import router as admin_categories_router
from app.api.admin_commission_rules import router as admin_commission_rules_router
from app.api.admin_shipping_rules import router as admin_shipping_rules_router
from app.api.admin_tax_rules import router as admin_tax_rules_router
from app.api.admin_orders import router as admin_orders_router
from app.api.admin_products import router as admin_products_router
from app.api.admin_payment_capture_conflicts import (
    router as admin_payment_capture_conflicts_router,
)
from app.api.admin_refunds import router as admin_refunds_router
from app.api.admin_return_policies import router as admin_return_policies_router
from app.api.admin_returns import router as admin_returns_router
from app.api.admin_settlements import router as admin_settlements_router
from app.api.marketplace_catalog import router as marketplace_catalog_router
from app.api.marketplace_customers import router as marketplace_customers_router
from app.api.marketplace_carts import router as marketplace_carts_router
from app.api.marketplace_refunds import router as marketplace_refunds_router
from app.api.marketplace_returns import router as marketplace_returns_router
from app.api.businesses import router as businesses_router
from app.api.stores import router as stores_router
from app.api.categories import router as categories_router
from app.api.products import router as products_router
from app.api.product_media import router as product_media_router
from app.api.product_variants import router as product_variants_router
from app.api.inventory import router as inventory_router
from app.api.customers import router as customers_router
from app.api.customer_addresses import router as customer_addresses_router
from app.api.carts import router as carts_router
from app.api.marketplace_orders import router as marketplace_orders_router
from app.api.marketplace_payments import router as marketplace_payments_router
from app.api.seller_orders import router as seller_orders_router
from app.api.seller_settlements import router as seller_settlements_router
from app.api import orders
from app.api.payments import router as payments_router
from app.api.payment_webhooks import router as payment_webhooks_router
from app.api.refunds import router as refunds_router
from app.api.shipments import router as shipments_router
from app.api.returns import router as returns_router
from app.api.return_policies import router as return_policies_router
from app.api.health import router as health_router
from app.api.monitoring import metrics_router, router as monitoring_router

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
        "Idempotency-Key",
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
        elapsed_seconds = time.perf_counter() - start
        duration_ms = round(elapsed_seconds * 1000, 2)
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or "unmatched"
        if settings.METRICS_ENABLED:
            http_requests_total.inc(
                method=request.method, path=route_path, status_code="500"
            )
            http_request_duration_seconds.observe(
                elapsed_seconds, method=request.method, path=route_path
            )
            http_errors_total.inc(
                method=request.method, path=route_path, status_class="5xx"
            )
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
        elapsed_seconds = time.perf_counter() - start
        duration_ms = round(elapsed_seconds * 1000, 2)
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or "unmatched"
        if settings.METRICS_ENABLED:
            http_requests_total.inc(
                method=request.method,
                path=route_path,
                status_code=str(response.status_code),
            )
            http_request_duration_seconds.observe(
                elapsed_seconds, method=request.method, path=route_path
            )
            if response.status_code >= 400:
                http_errors_total.inc(
                    method=request.method,
                    path=route_path,
                    status_class=f"{response.status_code // 100}xx",
                )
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
app.include_router(admin_sellers_router)
app.include_router(admin_categories_router)
app.include_router(admin_commission_rules_router)
app.include_router(admin_shipping_rules_router)
app.include_router(admin_tax_rules_router)
app.include_router(admin_orders_router)
app.include_router(admin_products_router)
app.include_router(admin_refunds_router)
app.include_router(admin_payment_capture_conflicts_router)
app.include_router(admin_return_policies_router)
app.include_router(admin_returns_router)
app.include_router(admin_settlements_router)
app.include_router(marketplace_catalog_router)
app.include_router(marketplace_customers_router)
app.include_router(marketplace_carts_router)
app.include_router(marketplace_refunds_router)
app.include_router(marketplace_returns_router)
app.include_router(businesses_router)
app.include_router(stores_router)
app.include_router(categories_router)
app.include_router(products_router)
app.include_router(product_media_router)
app.include_router(product_variants_router)
app.include_router(inventory_router)
app.include_router(customers_router)
app.include_router(customer_addresses_router)
app.include_router(carts_router)
app.include_router(marketplace_orders_router)
app.include_router(marketplace_payments_router)
app.include_router(seller_orders_router)
app.include_router(seller_settlements_router)
app.include_router(orders.router)
app.include_router(payments_router)
app.include_router(payment_webhooks_router)
app.include_router(refunds_router)
app.include_router(returns_router)
app.include_router(return_policies_router)
app.include_router(health_router)
app.include_router(monitoring_router)
app.include_router(metrics_router)

@app.get("/")
def root():
    return {
        "message": "Commerce Platform API is running"
    }
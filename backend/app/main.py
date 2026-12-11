import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI

from app.services.reconciliation_runner import (
    DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
    run_reconciliation_job,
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

logger = logging.getLogger(__name__)


async def _reconciliation_scheduler():
    while True:
        await asyncio.sleep(DEFAULT_RECONCILIATION_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(run_reconciliation_job)
        except Exception:
            logger.exception("Scheduled reconciliation run failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_reconciliation_scheduler())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(
    title="Commerce Platform API",
    description="Multi-tenant commerce SaaS platform",
    version="0.1.0",
    lifespan=lifespan,
)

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

@app.get("/")
def root():
    return {
        "message": "Commerce Platform API is running"
    }


@app.get("/health")
def health_check():
    return {
        "status": "healthy"
    }
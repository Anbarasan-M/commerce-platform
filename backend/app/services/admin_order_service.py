from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.services.marketplace_order_service import _serialize_seller_order_detail
from app.services.pagination import (
    apply_sorting,
    build_paginated_response,
    paginate_select,
)

ADMIN_ORDER_SORT_COLUMNS = {
    "created_at": Order.created_at,
    "updated_at": Order.updated_at,
    "total_amount": Order.total_amount,
    "status": Order.status,
    "payment_status": Order.payment_status,
    "order_number": Order.order_number,
}


class AdminOrderNotFoundError(ValueError):
    """Raised when a parent marketplace order cannot be found."""


def list_marketplace_orders_for_admin(
    db: Session,
    *,
    status: str | None = None,
    payment_status: str | None = None,
    refund_status: str | None = None,
    order_number: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """List parent marketplace orders (business_id IS NULL) without N+1 queries."""
    stmt = select(Order).where(Order.business_id.is_(None))
    if status:
        stmt = stmt.where(Order.status == status)
    if payment_status:
        stmt = stmt.where(Order.payment_status == payment_status)
    if refund_status:
        stmt = stmt.where(Order.refund_status == refund_status)
    if order_number:
        escaped = (
            order_number.strip()
            .upper()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        stmt = stmt.where(Order.order_number.ilike(f"%{escaped}%", escape="\\"))
    if date_from is not None:
        stmt = stmt.where(Order.created_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(Order.created_at <= date_to)

    stmt = apply_sorting(stmt, Order, ADMIN_ORDER_SORT_COLUMNS, sort_by, sort_order)
    orders, total = paginate_select(db, stmt, page=page, page_size=page_size)

    order_ids = [o.id for o in orders]
    so_counts: dict[UUID, int] = {}
    if order_ids:
        rows = db.execute(
            select(SellerOrder.marketplace_order_id, func.count(SellerOrder.id))
            .where(SellerOrder.marketplace_order_id.in_(order_ids))
            .group_by(SellerOrder.marketplace_order_id)
        ).all()
        so_counts = {oid: int(cnt) for oid, cnt in rows}

    items = [
        {
            "id": o.id,
            "order_number": o.order_number,
            "is_guest": o.customer_id is None,
            "customer_id": o.customer_id,
            "customer_name": o.customer_name,
            "currency": o.currency,
            "subtotal": o.subtotal,
            "shipping_fee": o.shipping_fee,
            "discount_amount": o.discount_amount,
            "tax_amount": o.tax_amount,
            "total_amount": o.total_amount,
            "status": o.status,
            "payment_status": o.payment_status,
            "refund_status": o.refund_status,
            "seller_order_count": so_counts.get(o.id, 0),
            "created_at": o.created_at,
            "updated_at": o.updated_at,
        }
        for o in orders
    ]
    return build_paginated_response(items, total, page, page_size)


def get_marketplace_order_for_admin(db: Session, order_id: UUID) -> dict:
    """Fetch a parent marketplace order with SellerOrder financial breakdowns and payment/refund summaries."""
    order = db.execute(
        select(Order).where(
            Order.id == order_id,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if order is None:
        raise AdminOrderNotFoundError("Marketplace order not found")

    seller_orders = list(
        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.created_at.asc(), SellerOrder.id.asc())
        )
        .scalars()
        .all()
    )

    biz_ids = {so.business_id for so in seller_orders}
    biz_map: dict[UUID, Business] = {}
    if biz_ids:
        biz_rows = (
            db.execute(select(Business).where(Business.id.in_(biz_ids)))
            .scalars()
            .all()
        )
        biz_map = {b.id: b for b in biz_rows}

    order_items = list(
        db.execute(
            select(OrderItem)
            .where(OrderItem.order_id == order.id)
            .order_by(OrderItem.created_at.asc(), OrderItem.id.asc())
        )
        .scalars()
        .all()
    )
    items_by_so: dict[UUID | None, list[OrderItem]] = {}
    for item in order_items:
        items_by_so.setdefault(item.seller_order_id, []).append(item)

    payments = list(
        db.execute(
            select(Payment)
            .where(Payment.order_id == order.id)
            .order_by(Payment.created_at.desc(), Payment.id.desc())
        )
        .scalars()
        .all()
    )
    payment_ids = [p.id for p in payments]
    refunds: list[Refund] = []
    if payment_ids:
        refunds = list(
            db.execute(
                select(Refund)
                .where(Refund.payment_id.in_(payment_ids))
                .order_by(Refund.created_at.desc(), Refund.id.desc())
            )
            .scalars()
            .all()
        )

    serialized_sos = []
    for so in seller_orders:
        data = _serialize_seller_order_detail(so, items_by_so.get(so.id, []))
        biz = biz_map.get(so.business_id)
        data["business_name"] = biz.name if biz else None
        data["business_slug"] = biz.slug if biz else None
        serialized_sos.append(data)

    addr = order.shipping_address if isinstance(order.shipping_address, dict) else {}
    return {
        "id": order.id,
        "order_number": order.order_number,
        "is_guest": order.customer_id is None,
        "customer_id": order.customer_id,
        "customer_name": order.customer_name,
        "shipping_city": addr.get("city"),
        "shipping_state": addr.get("state"),
        "shipping_country_code": addr.get("country_code"),
        "currency": order.currency,
        "subtotal": order.subtotal,
        "shipping_fee": order.shipping_fee,
        "discount_amount": order.discount_amount,
        "tax_amount": order.tax_amount,
        "total_amount": order.total_amount,
        "status": order.status,
        "payment_status": order.payment_status,
        "refund_status": order.refund_status,
        "seller_orders": serialized_sos,
        "payments": payments,
        "refunds": refunds,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from math import ceil
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy import select

from app.core.metrics import checkout_failures_total, orders_created_total
from app.models.business import Business
from app.models.cart import Cart
from app.models.cart_item import CartItem

from app.models.order import Order
from app.models.order_item import OrderItem

from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store

from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.payment import Payment
from app.models.seller_order import SellerOrder

from app.schemas.refund import RefundCreate

from app.services.inventory_reservation_service import (
    consume_inventory_for_order_item,
    create_reservation_for_order_item,
    release_reservations_for_marketplace_order,
)

from app.services.order_payment_service import (
    get_order_net_paid,
    recalculate_order_payment_status,
)
from app.services.refund_service import (
    _create_refund_record,
    submit_refund_to_razorpay,
)

import logging

logger = logging.getLogger(__name__)


def generate_order_number():

    return f"ORD-{uuid.uuid4().hex[:12].upper()}"


def checkout_cart(
    db: Session,
    cart: Cart,
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    shipping_address: dict
):

    try:

        # 1. Lock and reload the cart

        locked_cart = db.execute(
            select(Cart)
            .where(Cart.id == cart.id)
            .with_for_update()
        ).scalar_one_or_none()

        if not locked_cart:
            raise ValueError("Cart not found")

        if locked_cart.status != "active":
            raise ValueError("Cart is no longer active")

        expires_at = (
            locked_cart.expires_at.replace(tzinfo=timezone.utc)
            if locked_cart.expires_at.tzinfo is None
            else locked_cart.expires_at
        )

        if expires_at <= datetime.now(timezone.utc):
            locked_cart.status = "expired"
            raise ValueError("Cart has expired")

        # Enforce seller approval and active store/business on legacy checkout
        business = (
            db.query(Business)
            .filter(Business.id == locked_cart.business_id)
            .first()
        )
        store = (
            db.query(Store)
            .filter(
                Store.id == locked_cart.store_id,
                Store.business_id == locked_cart.business_id,
            )
            .first()
        )
        if (
            not business
            or not store
            or business.status != "active"
            or business.approval_status != "approved"
            or store.status != "active"
        ):
            raise PermissionError("Store is not available for transactions")

        # 2. Prevent duplicate checkout

        existing_order = (
            db.query(Order)
            .filter(Order.cart_id == locked_cart.id)
            .first()
        )

        if existing_order:
            raise ValueError("This cart has already been checked out")

        # 3. Fetch cart items

        cart_items = (
            db.query(CartItem)
            .filter(CartItem.cart_id == locked_cart.id)
            .order_by(CartItem.variant_id.asc())
            .all()
        )

        if not cart_items:
            raise ValueError("Cannot checkout an empty cart")

        order_items = []
        inv_by_variant = {}

        subtotal = Decimal("0.00")

        # 4. Validate products and reserve inventory

        for cart_item in cart_items:

            variant = (
                db.query(ProductVariant)
                .join(
                    Product,
                    Product.id == ProductVariant.product_id
                )
                .filter(
                    ProductVariant.id == cart_item.variant_id,
                    Product.business_id == locked_cart.business_id,
                    Product.store_id == locked_cart.store_id,
                    Product.status == "active",
                    ProductVariant.status == "active"
                )
                .first()
            )

            if not variant:
                raise ValueError(
                    "A product in your cart is no longer available"
                )

            # Lock inventory row to prevent concurrent reservations.

            inventory = db.execute(
                select(Inventory)
                .where(
                    Inventory.variant_id == variant.id
                )
                .with_for_update()
            ).scalar_one_or_none()

            if not inventory:
                raise ValueError(
                    f"Insufficient stock for {variant.sku}"
                )

            available_quantity = (
                inventory.quantity_on_hand
                - inventory.reserved_quantity
            )

            if cart_item.quantity > available_quantity:
                raise ValueError(
                    f"Insufficient stock for {variant.sku}"
                )

            # Validate the latest product price.

            if variant.price != cart_item.unit_price:
                raise ValueError(
                    f"Price changed for {variant.sku}. "
                    "Please review your cart."
                )

            product = (
                db.query(Product)
                .filter(Product.id == variant.product_id)
                .first()
            )

            line_total = (
                variant.price * cart_item.quantity
            )

            subtotal += line_total

            # Reserve stock.

            inventory.reserved_quantity += cart_item.quantity
            inv_by_variant[variant.id] = inventory

            # Prepare order item snapshot.

            order_items.append(
                OrderItem(
                    product_id=product.id,
                    variant_id=variant.id,
                    product_name=product.name,
                    variant_name=variant.name,
                    sku=variant.sku,
                    quantity=cart_item.quantity,
                    unit_price=variant.price,
                    line_total=line_total
                )
            )

        # 5. Calculate order total.

        shipping_fee = Decimal("0.00")
        discount_amount = Decimal("0.00")

        total_amount = (
            subtotal
            + shipping_fee
            - discount_amount
        )

        # 6. Create order.

        order = Order(
            order_number=generate_order_number(),

            business_id=locked_cart.business_id,
            store_id=locked_cart.store_id,

            cart_id=locked_cart.id,
            customer_id=locked_cart.customer_id,

            customer_name=customer_name,
            customer_email=str(customer_email),
            customer_phone=customer_phone,

            shipping_address=shipping_address,

            subtotal=subtotal,
            shipping_fee=shipping_fee,
            discount_amount=discount_amount,
            total_amount=total_amount,

            status="pending",
            payment_status="unpaid"
        )

        db.add(order)

        db.flush()

        seller_order = SellerOrder(
            marketplace_order_id=order.id,
            seller_order_number=f"SO-{order.order_number}"[:50],
            business_id=locked_cart.business_id,
            store_id=locked_cart.store_id,
            currency=order.currency,
            subtotal=order.subtotal,
            shipping_fee=order.shipping_fee,
            discount_amount=order.discount_amount,
            total_amount=order.total_amount,
            status="pending",
        )
        db.add(seller_order)
        db.flush()

        # 7. Attach order items & inventory reservations.
        for item in order_items:
            item.order_id = order.id
            item.seller_order_id = seller_order.id
            db.add(item)
            db.flush()
            if item.variant_id is not None:
                inv = inv_by_variant[item.variant_id]
                # inventory.reserved_quantity was already incremented above
                inv.reserved_quantity -= item.quantity
                create_reservation_for_order_item(
                    db,
                    inventory=inv,
                    order_item=item,
                    marketplace_order_id=order.id,
                    seller_order_id=seller_order.id,
                )

        # 8. Convert cart.

        locked_cart.status = "converted"

        # 9. Commit everything together.

        db.commit()

        db.refresh(order)
        orders_created_total.inc()

        logger.info(
            "Order created via checkout",
            extra={
                "business_id": str(order.business_id),
                "store_id": str(order.store_id),
                "order_id": str(order.id),
                "total_amount": str(order.total_amount),
            },
        )

        return get_order_details(
            db,
            order
        )

    except Exception:
        checkout_failures_total.inc()
        db.rollback()
        raise


def _serialize_order_details(order: Order, items: list[OrderItem]) -> dict:
    return {
        "id": order.id,
        "order_number": order.order_number,
        "business_id": order.business_id,
        "store_id": order.store_id,
        "customer_id": order.customer_id,
        "customer_name": order.customer_name,
        "customer_email": order.customer_email,
        "customer_phone": order.customer_phone,
        "shipping_address": order.shipping_address,
        "subtotal": order.subtotal,
        "shipping_fee": order.shipping_fee,
        "discount_amount": order.discount_amount,
        "total_amount": order.total_amount,
        "status": order.status,
        "payment_status": order.payment_status,
        "items": items,
        "created_at": order.created_at,
    }


def get_order_details(
    db: Session,
    order: Order
):
    items = (
        db.query(OrderItem)
        .filter(OrderItem.order_id == order.id)
        .all()
    )
    return _serialize_order_details(order, items)


def get_order_by_id(
    db: Session,
    business_id: UUID,
    order_id: UUID
):

    order = (
        db.query(Order)
        .filter(
            Order.id == order_id,
            Order.business_id == business_id
        )
        .first()
    )

    if not order:
        raise ValueError("Order not found")

    return get_order_details(
        db,
        order
    )


ORDER_SORT_COLUMNS = {
    "created_at": Order.created_at,
    "total_amount": Order.total_amount,
    "status": Order.status,
}


def get_business_orders(
    db: Session,
    business_id: UUID,
    page: int = 1,
    page_size: int = 10,
    status: str | None = None,
    payment_status: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    sort_column = ORDER_SORT_COLUMNS.get(sort_by)
    if sort_column is None:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")

    if sort_order not in {"asc", "desc"}:
        raise ValueError(f"Unsupported sort_order: {sort_order}")

    query = db.query(Order).filter(Order.business_id == business_id)

    if status:
        query = query.filter(Order.status == status)

    if payment_status:
        query = query.filter(Order.payment_status == payment_status)

    if date_from:
        query = query.filter(Order.created_at >= date_from)

    if date_to:
        query = query.filter(Order.created_at <= date_to)

    total = query.count()
    total_pages = ceil(total / page_size) if total else 0
    skip = (page - 1) * page_size

    if total == 0 or skip >= total:
        return {
            "items": [],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    order_expr = (
        sort_column.asc() if sort_order == "asc" else sort_column.desc()
    )
    tie_breaker = Order.id.asc() if sort_order == "asc" else Order.id.desc()

    orders = (
        query.order_by(order_expr, tie_breaker)
        .offset(skip)
        .limit(page_size)
        .all()
    )

    order_ids = [order.id for order in orders]
    all_items = (
        db.query(OrderItem)
        .filter(OrderItem.order_id.in_(order_ids))
        .all()
    )
    items_by_order: dict[UUID, list[OrderItem]] = {}
    for item in all_items:
        items_by_order.setdefault(item.order_id, []).append(item)

    return {
        "items": [
            _serialize_order_details(order, items_by_order.get(order.id, []))
            for order in orders
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }

ALLOWED_TRANSITIONS = {
    "pending": {"confirmed", "cancelled"},
    "confirmed": {"processing", "cancelled"},
    "processing": {"cancelled"},
    "shipped": {"delivered"},
    "delivered": set(),
    "cancelled": set(),
}


def update_order_status(
    db: Session,
    business_id,
    order_id,
    new_status: str,
):
    refund_ids = []

    try:
        # Lock the order to prevent concurrent status changes.
        order = db.execute(
            select(Order)
            .where(
                Order.id == order_id,
                Order.business_id == business_id,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if not order:
            raise ValueError("Order not found")

        current_status = order.status
        
        # Recalculate payment status before validating the transition.
        recalculate_order_payment_status(db, order)

        # Payment validation for fulfilment transitions.
        if new_status in {
            "confirmed",
            "processing",
            "shipped",
        }:
            net_paid = get_order_net_paid(db, order)

            if net_paid < Decimal(str(order.total_amount)):
                raise ValueError(
                    f"Cannot move order to {new_status}. "
                    f"Outstanding amount: "
                    f"{order.total_amount - net_paid}"
                )

        allowed_statuses = ALLOWED_TRANSITIONS.get(
            current_status,
            set(),
        )

        if new_status not in allowed_statuses:
            raise ValueError(
                f"Cannot change order status from "
                f"{current_status} to {new_status}"
            )

        # Retrieve order items.
        order_items = db.execute(
            select(OrderItem).where(
                OrderItem.order_id == order.id
            )
        ).scalars().all()

        # Cancellation: release previously reserved stock idempotently.
        if new_status == "cancelled":
            released = release_reservations_for_marketplace_order(
                db, order.id, release_status="released"
            )
            if released == 0:
                # Fallback for legacy pre-migration orders without InventoryReservation
                for item in order_items:
                    if item.variant_id is None:
                        continue
                    inventory = db.execute(
                        select(Inventory)
                        .where(Inventory.variant_id == item.variant_id)
                        .with_for_update()
                    ).scalar_one_or_none()
                    if inventory and inventory.reserved_quantity >= item.quantity:
                        inventory.reserved_quantity -= item.quantity

            # Lock all payments belonging to this order.
            payments = db.execute(
                select(Payment)
                .where(
                    Payment.order_id == order.id,
                    Payment.business_id == business_id,
                )
                .order_by(Payment.id)
                .with_for_update()
            ).scalars().all()

            # Create refunds for captured payments.
            for payment in payments:
                if payment.status not in {
                    "captured",
                    "partially_refunded",
                }:
                    continue

                refund = _create_refund_record(
                    db=db,
                    payment=payment,
                    refund_data=RefundCreate(
                        amount=None,
                        reason="Order cancelled",
                        speed_requested="normal",
                    ),
                    user_id=None,
                )
                refund_ids.append(refund.id)

        # Shipping: deduct stock and release its reservation.
        if new_status == "shipped":
            for item in order_items:
                consume_inventory_for_order_item(
                    db,
                    order_item=item,
                    quantity_to_consume=item.quantity,
                    reason=f"Order {order.order_number} shipped",
                )

        order.status = new_status
        # Sync 1:1 SellerOrder status if present
        so = db.execute(
            select(SellerOrder).where(
                SellerOrder.marketplace_order_id == order.id,
                SellerOrder.business_id == business_id,
            )
        ).scalar_one_or_none()
        if so is not None:
            so.status = new_status

        # Commit order cancellation, inventory release,
        # and refund records together.
        db.commit()

        # Submit refunds only after the transaction commits.
        for refund_id in refund_ids:
            try:
                submit_refund_to_razorpay(
                    db=db,
                    business_id=business_id,
                    refund_id=refund_id,
                )
            except Exception as exc:
                # Cancellation is already committed.
                # Keep the refund available for reconciliation.
                logger.exception(
                    "Failed to submit refund %s",
                    refund_id,
                )
                db.rollback()

        db.refresh(order)

        logger.info(
            "Order status updated",
            extra={
                "business_id": str(business_id),
                "order_id": str(order.id),
                "status": order.status,
            },
        )

        return order

    except Exception:
        db.rollback()
        raise
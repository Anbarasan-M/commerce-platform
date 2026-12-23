from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
from math import ceil
import uuid
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.metrics import checkout_failures_total, orders_created_total
from app.models.business import Business
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.checkout_idempotency import CheckoutIdempotencyKey
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.product import Product
from app.models.product_category import ProductCategory
from app.models.product_variant import ProductVariant
from app.models.refund import Refund
from app.models.seller_order import SellerOrder
from app.models.shipment import Shipment
from app.models.store import Store
from app.services.business_notifications import (
    notify_order_cancelled_in_tx,
    notify_order_placed_in_tx,
    notify_seller_new_order_in_tx,
    notify_seller_order_cancelled_in_tx,
)
from app.services.return_policy_service import resolve_return_policy
from app.services.shipping_tax_service import (
    OrderLineInput,
    SellerOrderPricingInput,
    ZERO_MONEY,
    calculate_marketplace_totals,
)


class CheckoutIdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a materially different checkout request."""


def normalize_checkout_idempotency_key(raw_key: str | None) -> str | None:
    if raw_key is None:
        return None
    cleaned = raw_key.strip()
    if not cleaned:
        raise ValueError("Idempotency-Key cannot be blank")
    if len(cleaned) > 128:
        raise ValueError("Idempotency-Key cannot exceed 128 characters")
    return cleaned


def compute_checkout_request_hash(
    *,
    cart_id: UUID | None = None,
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    shipping_address: dict,
) -> str:
    payload = {
        "cart_id": str(cart_id) if cart_id is not None else None,
        "customer_name": customer_name.strip(),
        "customer_email": str(customer_email).strip().lower(),
        "customer_phone": customer_phone.strip(),
        "shipping_address": shipping_address,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_checkout_scope_key(
    *,
    customer_id: UUID | None,
    customer_email: str,
) -> str:
    if customer_id is not None:
        return f"customer:{customer_id}"
    return f"guest:{str(customer_email).strip().lower()}"


def lookup_checkout_idempotency_result(
    db: Session,
    *,
    scope_key: str,
    idempotency_key: str,
    request_hash: str,
) -> dict | None:
    """Return existing serialized order if (scope_key, idempotency_key) matches request_hash."""
    record = db.execute(
        select(CheckoutIdempotencyKey).where(
            CheckoutIdempotencyKey.scope_key == scope_key,
            CheckoutIdempotencyKey.idempotency_key == idempotency_key,
        )
    ).scalar_one_or_none()
    if record is None:
        return None
    if record.request_hash != request_hash:
        raise CheckoutIdempotencyConflictError(
            "Idempotency-Key was already used with a different checkout payload"
        )
    order = db.execute(
        select(Order).where(
            Order.id == record.order_id,
            Order.business_id.is_(None),
        )
    ).scalar_one_or_none()
    if order is None:
        raise CheckoutIdempotencyConflictError(
            "Idempotency-Key references an unavailable order"
        )
    return serialize_marketplace_order(db, order)
from app.services.inventory_reservation_service import (
    create_reservation_for_order_item,
    default_reservation_expiry,
    release_reservations_for_marketplace_order,
    release_reservations_for_seller_order,
)
from app.services.order_payment_service import (
    LOCAL_CANCELLATION_FAILURE_REASON,
    close_open_payments_on_locked_order,
    get_order_payment_coverage,
    lock_order_payments_for_update,
    recalculate_order_payment_status,
)

logger = logging.getLogger(__name__)


def generate_order_number() -> str:
    return f"ORD-{uuid.uuid4().hex[:12].upper()}"


def generate_seller_order_number() -> str:
    return f"SO-{uuid.uuid4().hex[:12].upper()}"


def recalculate_marketplace_order_status(
    db: Session,
    order: Order,
    seller_orders: list[SellerOrder] | None = None,
) -> str:
    """Deterministically derive parent Marketplace Order fulfillment status from SellerOrders."""
    if seller_orders is None:
        seller_orders = (
            db.execute(
                select(SellerOrder)
                .where(SellerOrder.marketplace_order_id == order.id)
                .order_by(SellerOrder.id.asc())
            )
            .scalars()
            .all()
        )

    if not seller_orders:
        return order.status

    statuses = [so.status for so in seller_orders]
    if all(s == "cancelled" for s in statuses):
        order.status = "cancelled"
        return order.status

    active = [s for s in statuses if s != "cancelled"]
    if all(s == "delivered" for s in active):
        order.status = "delivered"
    elif all(s == "shipped" for s in active) and len(active) == len(statuses):
        order.status = "shipped"
    elif any(s in {"shipped", "partially_shipped", "delivered"} for s in active):
        order.status = "partially_fulfilled"
    elif all(s == "processing" for s in active):
        order.status = "processing"
    elif any(s in {"confirmed", "processing"} for s in active):
        order.status = "confirmed"
    else:
        order.status = "pending"

    return order.status


def _serialize_seller_order(
    so: SellerOrder,
    items: list[OrderItem],
    shipments: list[Shipment] | None = None,
) -> dict:
    return {
        "id": so.id,
        "marketplace_order_id": so.marketplace_order_id,
        "seller_order_number": so.seller_order_number,
        "business_id": so.business_id,
        "store_id": so.store_id,
        "currency": so.currency,
        "subtotal": so.subtotal,
        "shipping_fee": so.shipping_fee,
        "discount_amount": so.discount_amount,
        "tax_amount": so.tax_amount,
        "total_amount": so.total_amount,
        "status": so.status,
        "refund_status": so.refund_status,
        "items": items,
        "shipments": shipments if shipments is not None else [],
        "created_at": so.created_at,
        "updated_at": so.updated_at,
    }


def _serialize_seller_order_detail(so: SellerOrder, items: list[OrderItem]) -> dict:
    """Serialize SellerOrder with financial breakdown for authorized seller/admin views only."""
    data = _serialize_seller_order(so, items)
    data["commission_rate"] = so.commission_rate
    data["commission_amount"] = so.commission_amount
    data["gateway_fee_amount"] = so.gateway_fee_amount
    data["net_seller_amount"] = so.net_seller_amount
    return data


def serialize_marketplace_order(db: Session, order: Order) -> dict:
    seller_orders = (
        db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.created_at.asc(), SellerOrder.id.asc())
        )
        .scalars()
        .all()
    )
    items = (
        db.execute(
            select(OrderItem)
            .where(OrderItem.order_id == order.id)
            .order_by(OrderItem.created_at.asc(), OrderItem.id.asc())
        )
        .scalars()
        .all()
    )
    items_by_so: dict[UUID | None, list[OrderItem]] = {}
    for item in items:
        items_by_so.setdefault(item.seller_order_id, []).append(item)

    shipments = (
        db.execute(
            select(Shipment)
            .where(Shipment.order_id == order.id)
            .options(selectinload(Shipment.items))
            .order_by(Shipment.created_at.asc(), Shipment.id.asc())
        )
        .scalars()
        .all()
    )
    shipments_by_so: dict[UUID | None, list[Shipment]] = {}
    for shp in shipments:
        shipments_by_so.setdefault(shp.seller_order_id, []).append(shp)

    return {
        "id": order.id,
        "order_number": order.order_number,
        "customer_id": order.customer_id,
        "customer_name": order.customer_name,
        "customer_email": order.customer_email,
        "customer_phone": order.customer_phone,
        "shipping_address": order.shipping_address,
        "currency": order.currency,
        "subtotal": order.subtotal,
        "shipping_fee": order.shipping_fee,
        "discount_amount": order.discount_amount,
        "tax_amount": order.tax_amount,
        "total_amount": order.total_amount,
        "status": order.status,
        "payment_status": order.payment_status,
        "refund_status": order.refund_status,
        "seller_orders": [
            _serialize_seller_order(
                so,
                items_by_so.get(so.id, []),
                shipments_by_so.get(so.id, []),
            )
            for so in seller_orders
        ],
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def checkout_marketplace_cart(
    db: Session,
    *,
    cart: Cart,
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    shipping_address: dict,
    reservation_expires_at: datetime | None = None,
    idempotency_key: str | None = None,
    scope_key: str | None = None,
    request_hash: str | None = None,
) -> dict:
    """
    Atomically convert a multi-seller marketplace cart into 1 parent Order,
    N SellerOrders (one per seller), OrderItems, and InventoryReservations.

    Canonical lock order: Cart -> Inventory (variant_id ASC).
    """
    clean_idem_key = normalize_checkout_idempotency_key(idempotency_key)
    eff_scope_key = None
    eff_req_hash = None
    if clean_idem_key is not None:
        eff_scope_key = scope_key or build_checkout_scope_key(
            customer_id=cart.customer_id,
            customer_email=customer_email,
        )
        eff_req_hash = request_hash or compute_checkout_request_hash(
            cart_id=cart.id,
            customer_name=customer_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            shipping_address=shipping_address,
        )

    try:
        if clean_idem_key is not None and eff_scope_key is not None and eff_req_hash is not None:
            existing_idem = lookup_checkout_idempotency_result(
                db,
                scope_key=eff_scope_key,
                idempotency_key=clean_idem_key,
                request_hash=eff_req_hash,
            )
            if existing_idem is not None:
                return existing_idem

        locked_cart = db.execute(
            select(Cart)
            .where(Cart.id == cart.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not locked_cart:
            raise ValueError("Cart not found")

        # Re-check idempotency AFTER acquiring the Cart row lock so a concurrent winner
        # with the same (scope_key, idempotency_key) returns cleanly instead of raising.
        if clean_idem_key is not None and eff_scope_key is not None and eff_req_hash is not None:
            existing_idem = lookup_checkout_idempotency_result(
                db,
                scope_key=eff_scope_key,
                idempotency_key=clean_idem_key,
                request_hash=eff_req_hash,
            )
            if existing_idem is not None:
                return existing_idem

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

        existing_order = (
            db.query(Order).filter(Order.cart_id == locked_cart.id).first()
        )
        if existing_order:
            raise ValueError("This cart has already been checked out")

        cart_items = (
            db.query(CartItem)
            .filter(CartItem.cart_id == locked_cart.id)
            .order_by(CartItem.variant_id.asc())
            .all()
        )
        if not cart_items:
            raise ValueError("Cannot checkout an empty cart")

        # Lock all needed Inventory rows in deterministic variant_id ASC order
        variant_ids = [ci.variant_id for ci in cart_items]
        inventories = (
            db.execute(
                select(Inventory)
                .where(Inventory.variant_id.in_(variant_ids))
                .order_by(Inventory.variant_id.asc())
                .with_for_update()
            )
            .scalars()
            .all()
        )
        inv_by_variant = {inv.variant_id: inv for inv in inventories}

        seller_groups: dict[UUID, dict] = {}
        grand_subtotal = Decimal("0.00")

        for cart_item in cart_items:
            row = (
                db.query(ProductVariant, Product, Store, Business)
                .join(Product, Product.id == ProductVariant.product_id)
                .join(Store, Store.id == Product.store_id)
                .join(Business, Business.id == Product.business_id)
                .filter(
                    ProductVariant.id == cart_item.variant_id,
                    ProductVariant.status == "active",
                    Product.status == "active",
                    Store.status == "active",
                    Business.status == "active",
                    Business.approval_status == "approved",
                )
                .first()
            )
            if not row:
                raise ValueError(
                    "A product in your cart is no longer available"
                )
            variant, product, store, business = row

            if business.currency.upper() != locked_cart.currency.upper():
                raise ValueError(
                    f"Currency mismatch for {variant.sku}: expected {locked_cart.currency}"
                )

            inventory = inv_by_variant.get(variant.id)
            if not inventory:
                raise ValueError(f"Insufficient stock for {variant.sku}")

            available_qty = inventory.quantity_on_hand - inventory.reserved_quantity
            if cart_item.quantity > available_qty:
                raise ValueError(f"Insufficient stock for {variant.sku}")

            if variant.price != cart_item.unit_price:
                raise ValueError(
                    f"Price changed for {variant.sku}. Please review your cart."
                )

            line_total = variant.price * cart_item.quantity
            grand_subtotal += line_total

            group = seller_groups.setdefault(
                business.id,
                {
                    "business": business,
                    "store": store,
                    "subtotal": Decimal("0.00"),
                    "entries": [],
                },
            )
            group["subtotal"] += line_total
            group["entries"].append(
                {
                    "cart_item_id": cart_item.id,
                    "product": product,
                    "variant": variant,
                    "inventory": inventory,
                    "quantity": cart_item.quantity,
                    "unit_price": variant.price,
                    "line_total": line_total,
                }
            )

        # Perform read-only shipping & tax rule lookups and Decimal calculations
        # using the exact same shared service as cart preview BEFORE creating any
        # Order/SellerOrder/OrderItem or financial records. Zero rule-row locks taken.
        dest_country = (
            shipping_address.get("country_code")
            if isinstance(shipping_address, dict)
            else None
        )
        dest_region = (
            shipping_address.get("state")
            if isinstance(shipping_address, dict)
            else None
        )
        if not dest_country or not str(dest_country).strip():
            raise ValueError("Shipping destination country_code is required")

        seller_pricing_inputs = [
            SellerOrderPricingInput(
                business_id=biz_id,
                currency=grp["business"].currency.upper(),
                discount_amount=ZERO_MONEY,
                lines=[
                    OrderLineInput(
                        line_key=str(entry["cart_item_id"]),
                        line_total=entry["line_total"].quantize(Decimal("0.01")),
                        tax_class=entry["product"].tax_class or "standard",
                    )
                    for entry in grp["entries"]
                ],
            )
            for biz_id, grp in seller_groups.items()
        ]
        pricing = calculate_marketplace_totals(
            db,
            seller_inputs=seller_pricing_inputs,
            expected_currency=locked_cart.currency.upper(),
            country_code=str(dest_country),
            region=str(dest_region) if dest_region is not None else None,
        )
        pricing_by_biz = {so_res.business_id: so_res for so_res in pricing.seller_orders}

        # Batch-load product categories and resolve return-window policy snapshots
        # read-only (zero policy-row locks) before creating Order/SellerOrder/OrderItem rows.
        all_product_ids = {
            entry["product"].id
            for grp in seller_groups.values()
            for entry in grp["entries"]
        }
        category_ids_by_product: dict[UUID, list[UUID]] = {}
        if all_product_ids:
            for prod_id, cat_id in db.execute(
                select(ProductCategory.product_id, ProductCategory.category_id).where(
                    ProductCategory.product_id.in_(all_product_ids)
                )
            ).all():
                category_ids_by_product.setdefault(prod_id, []).append(cat_id)

        return_policy_by_cart_item: dict[UUID, tuple[object | None, dict]] = {}
        for biz_id, grp in seller_groups.items():
            for entry in grp["entries"]:
                prod = entry["product"]
                return_policy_by_cart_item[entry["cart_item_id"]] = resolve_return_policy(
                    db,
                    product_id=prod.id,
                    category_ids=category_ids_by_product.get(prod.id, []),
                    business_id=biz_id,
                )

        # Create parent Marketplace Order with immutable aggregate snapshots
        order = Order(
            order_number=generate_order_number(),
            business_id=None,
            store_id=None,
            cart_id=locked_cart.id,
            customer_id=locked_cart.customer_id,
            customer_name=customer_name,
            customer_email=str(customer_email).strip().lower(),
            customer_phone=customer_phone,
            shipping_address=shipping_address,
            currency=pricing.currency,
            subtotal=pricing.subtotal,
            shipping_fee=pricing.shipping_fee,
            discount_amount=pricing.discount_amount,
            tax_amount=pricing.tax_amount,
            tax_snapshot=pricing.tax_snapshot,
            total_amount=pricing.total_amount,
            status="pending",
            payment_status="unpaid",
            refund_status="none",
        )
        db.add(order)
        db.flush()

        res_expiry = reservation_expires_at or default_reservation_expiry()

        # Create SellerOrders, OrderItems, and InventoryReservations with immutable snapshots
        created_seller_orders: list[SellerOrder] = []
        for business_id, group in seller_groups.items():
            so_pricing = pricing_by_biz[business_id]
            line_tax_by_key = {ln.line_key: ln for ln in so_pricing.lines}
            seller_order = SellerOrder(
                marketplace_order_id=order.id,
                seller_order_number=generate_seller_order_number(),
                business_id=business_id,
                store_id=group["store"].id,
                currency=so_pricing.currency,
                subtotal=so_pricing.subtotal,
                shipping_fee=so_pricing.shipping_fee,
                discount_amount=so_pricing.discount_amount,
                tax_amount=so_pricing.tax_amount,
                tax_snapshot=so_pricing.tax_snapshot,
                shipping_rule_snapshot=so_pricing.shipping_rule_snapshot,
                total_amount=so_pricing.total_amount,
                status="pending",
            )
            db.add(seller_order)
            db.flush()
            created_seller_orders.append(seller_order)

            for entry in group["entries"]:
                product = entry["product"]
                variant = entry["variant"]
                line_res = line_tax_by_key[str(entry["cart_item_id"])]
                order_item_id = uuid.uuid4()
                rp_policy, rp_snap_base = return_policy_by_cart_item[entry["cart_item_id"]]
                rp_snapshot = {
                    **rp_snap_base,
                    "order_id": str(order.id),
                    "seller_order_id": str(seller_order.id),
                    "order_item_id": str(order_item_id),
                }
                order_item = OrderItem(
                    id=order_item_id,
                    order_id=order.id,
                    seller_order_id=seller_order.id,
                    product_id=product.id,
                    variant_id=variant.id,
                    product_name=product.name,
                    variant_name=variant.name,
                    sku=variant.sku,
                    quantity=entry["quantity"],
                    unit_price=entry["unit_price"],
                    line_total=entry["line_total"],
                    tax_amount=line_res.tax_amount,
                    tax_snapshot=line_res.tax_snapshot,
                    return_window_days=(
                        int(rp_policy.return_window_days) if rp_policy is not None else None
                    ),
                    return_policy_snapshot=rp_snapshot,
                )
                db.add(order_item)
                db.flush()

                create_reservation_for_order_item(
                    db,
                    inventory=entry["inventory"],
                    order_item=order_item,
                    marketplace_order_id=order.id,
                    seller_order_id=seller_order.id,
                    expires_at=res_expiry,
                )

        if clean_idem_key is not None and eff_scope_key is not None and eff_req_hash is not None:
            db.add(
                CheckoutIdempotencyKey(
                    scope_key=eff_scope_key,
                    idempotency_key=clean_idem_key,
                    request_hash=eff_req_hash,
                    order_id=order.id,
                )
            )

        # Transactional notifications committed atomically with order creation.
        notify_order_placed_in_tx(db, order)
        for created_so in created_seller_orders:
            notify_seller_new_order_in_tx(db, created_so)

        locked_cart.status = "converted"
        db.commit()
        db.refresh(order)
        orders_created_total.inc()

        return serialize_marketplace_order(db, order)
    except IntegrityError:
        db.rollback()
        if clean_idem_key is not None and eff_scope_key is not None and eff_req_hash is not None:
            existing_idem = lookup_checkout_idempotency_result(
                db,
                scope_key=eff_scope_key,
                idempotency_key=clean_idem_key,
                request_hash=eff_req_hash,
            )
            if existing_idem is not None:
                return existing_idem
        raise ValueError("This cart has already been checked out")
    except Exception:
        checkout_failures_total.inc()
        db.rollback()
        raise


def list_customer_orders(
    db: Session,
    *,
    customer_id: UUID,
    page: int = 1,
    page_size: int = 10,
) -> dict:
    """List marketplace orders belonging to a specific customer."""
    query = db.query(Order).filter(Order.customer_id == customer_id)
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
    orders = (
        query.order_by(Order.created_at.desc(), Order.id.desc())
        .offset(skip)
        .limit(page_size)
        .all()
    )
    return {
        "items": [serialize_marketplace_order(db, o) for o in orders],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_customer_order_by_id(
    db: Session,
    *,
    customer_id: UUID,
    order_id: UUID,
) -> dict:
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.customer_id == customer_id)
        .first()
    )
    if not order:
        raise ValueError("Order not found")
    return serialize_marketplace_order(db, order)


def lookup_guest_order(
    db: Session,
    *,
    order_number: str,
    customer_email: str,
) -> dict:
    order = (
        db.query(Order)
        .filter(
            Order.order_number == order_number.strip().upper(),
            Order.customer_email == customer_email.strip().lower(),
            Order.business_id.is_(None),
            Order.customer_id.is_(None),
        )
        .first()
    )
    if not order:
        raise ValueError("Order not found")
    return serialize_marketplace_order(db, order)


def claim_guest_orders(
    db: Session,
    *,
    user,
    customer_id: UUID,
    order_numbers: list[str],
) -> dict:
    """Safely claim one or more guest marketplace orders for a verified authenticated customer.

    Requirements:
    - Authenticated user's email must be verified (user.is_verified is True).
    - Orders must be marketplace orders (Order.business_id IS NULL).
    - Order.customer_email (normalized) must exactly match user.email (normalized).
    - Already-claimed orders owned by this customer return idempotently as 'already_claimed'.
    - Registered/legacy/other-customer/wrong-email orders are rejected without leaking details.
    - Historical order, shipping, and payment snapshots remain untouched.
    - Rows are locked in canonical Order.id ASC order with populate_existing=True.
    """
    if not getattr(user, "is_verified", False):
        raise PermissionError(
            "Email verification is required before claiming guest orders"
        )

    normalized_numbers: list[str] = []
    seen: set[str] = set()
    for raw in order_numbers:
        num = (raw or "").strip().upper()
        if not num:
            raise ValueError("Order number cannot be blank")
        if num not in seen:
            seen.add(num)
            normalized_numbers.append(num)

    if not normalized_numbers:
        raise ValueError("At least one order number is required")

    verified_email = user.email.strip().lower()

    try:
        # Only marketplace orders (business_id IS NULL) are eligible for guest claiming.
        candidate_orders = db.execute(
            select(Order)
            .where(
                Order.order_number.in_(normalized_numbers),
                Order.business_id.is_(None),
            )
            .order_by(Order.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        orders_by_number = {order.order_number: order for order in candidate_orders}

        claimed: list[dict] = []
        already_claimed: list[dict] = []
        rejected: list[dict] = []

        for num in normalized_numbers:
            order = orders_by_number.get(num)
            if order is None:
                rejected.append(
                    {"order_number": num, "reason": "Order not found or not eligible for claiming"}
                )
                continue

            if order.customer_email.strip().lower() != verified_email:
                rejected.append(
                    {"order_number": num, "reason": "Order not found or not eligible for claiming"}
                )
                continue

            if order.customer_id == customer_id:
                already_claimed.append(serialize_marketplace_order(db, order))
                continue

            if order.customer_id is not None:
                rejected.append(
                    {"order_number": num, "reason": "Order not found or not eligible for claiming"}
                )
                continue

            order.customer_id = customer_id
            db.flush()
            claimed.append(serialize_marketplace_order(db, order))

        db.commit()
        return {
            "claimed": claimed,
            "already_claimed": already_claimed,
            "rejected": rejected,
        }
    except (PermissionError, ValueError):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def cancel_customer_unpaid_order(
    db: Session,
    *,
    customer_id: UUID,
    order_id: UUID,
) -> dict:
    """Allow a customer to cancel their unpaid pending marketplace order."""
    try:
        order = db.execute(
            select(Order)
            .where(Order.id == order_id, Order.customer_id == customer_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not order:
            raise ValueError("Order not found")
        if order.payment_status != "unpaid" or order.status != "pending":
            raise ValueError("Only unpaid pending orders can be cancelled here")

        seller_orders = db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()

        # Lock open Payments strictly before Inventory / InventoryReservation locks.
        payments = lock_order_payments_for_update(db, order.id)
        if recalculate_order_payment_status(db, order) != "unpaid":
            raise ValueError("Only unpaid pending orders can be cancelled here")

        close_open_payments_on_locked_order(
            db,
            order=order,
            payments=payments,
            failure_source="order_cancelled",
            failure_reason=LOCAL_CANCELLATION_FAILURE_REASON,
        )

        release_reservations_for_marketplace_order(
            db, order.id, release_status="released"
        )
        prev_order_status = order.status
        cancelled_sos: list[SellerOrder] = []
        for so in seller_orders:
            if so.status == "pending":
                so.status = "cancelled"
                cancelled_sos.append(so)
        recalculate_marketplace_order_status(db, order, seller_orders)
        for cancelled_so in cancelled_sos:
            notify_seller_order_cancelled_in_tx(db, cancelled_so)
        if prev_order_status != "cancelled" and order.status == "cancelled":
            notify_order_cancelled_in_tx(db, order)
        db.commit()
        db.refresh(order)
        return serialize_marketplace_order(db, order)
    except Exception:
        db.rollback()
        raise


def list_seller_orders(
    db: Session,
    *,
    business_id: UUID,
    status: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> dict:
    """List child SellerOrders isolated to a single seller business."""
    query = db.query(SellerOrder).filter(SellerOrder.business_id == business_id)
    if status:
        query = query.filter(SellerOrder.status == status)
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
    sos = (
        query.order_by(SellerOrder.created_at.desc(), SellerOrder.id.desc())
        .offset(skip)
        .limit(page_size)
        .all()
    )
    so_ids = [so.id for so in sos]
    items = (
        db.query(OrderItem)
        .filter(OrderItem.seller_order_id.in_(so_ids))
        .all()
    )
    items_by_so: dict[UUID, list[OrderItem]] = {}
    for item in items:
        items_by_so.setdefault(item.seller_order_id, []).append(item)

    return {
        "items": [
            _serialize_seller_order_detail(so, items_by_so.get(so.id, []))
            for so in sos
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_seller_order_by_id(
    db: Session,
    *,
    business_id: UUID,
    seller_order_id: UUID,
) -> dict:
    so = (
        db.query(SellerOrder)
        .filter(
            SellerOrder.id == seller_order_id,
            SellerOrder.business_id == business_id,
        )
        .first()
    )
    if not so:
        raise ValueError("Seller order not found")
    items = (
        db.query(OrderItem)
        .filter(OrderItem.seller_order_id == so.id)
        .all()
    )
    return _serialize_seller_order_detail(so, items)


SELLER_ORDER_TRANSITIONS = {
    "pending": {"confirmed", "cancelled"},
    "confirmed": {"processing", "cancelled"},
    "processing": {"cancelled"},
    "partially_shipped": set(),
    "shipped": set(),
    "delivered": set(),
    "cancelled": set(),
}


def update_seller_order_status(
    db: Session,
    *,
    business_id: UUID,
    seller_order_id: UUID,
    new_status: str,
) -> dict:
    """
    Transition a single SellerOrder's status without affecting sibling SellerOrders.

    Canonical lock order: Order -> SellerOrder (id ASC).
    """
    try:
        so_hint = db.execute(
            select(SellerOrder.id, SellerOrder.marketplace_order_id).where(
                SellerOrder.id == seller_order_id,
                SellerOrder.business_id == business_id,
            )
        ).one_or_none()
        if not so_hint:
            raise ValueError("Seller order not found")

        order = db.execute(
            select(Order)
            .where(Order.id == so_hint.marketplace_order_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalar_one_or_none()
        if not order:
            raise ValueError("Marketplace order not found")

        seller_orders = db.execute(
            select(SellerOrder)
            .where(SellerOrder.marketplace_order_id == order.id)
            .order_by(SellerOrder.id.asc())
            .execution_options(populate_existing=True)
            .with_for_update()
        ).scalars().all()
        so = next((s for s in seller_orders if s.id == seller_order_id), None)
        if not so:
            raise ValueError("Seller order not found")

        if new_status in {"confirmed", "processing"}:
            recalculate_order_payment_status(db, order)
            total_paid, _, net_paid = get_order_payment_coverage(db, order)
            order_total = Decimal(str(order.total_amount))
            if total_paid < order_total:
                raise ValueError(
                    f"Cannot move seller order to {new_status}. "
                    f"Outstanding amount: {order_total - total_paid}"
                )

            # Exclude cancelled sibling SellerOrders and subtract processed non-orphaned
            # refunds already settled against non-cancelled SellerOrders (e.g. delivered
            # return refunds) so refunding Seller A never blocks an adequately funded
            # active Seller B, while still blocking underfunded SellerOrders.
            active_seller_orders = [s for s in seller_orders if s.status != "cancelled"]
            active_so_ids = [s.id for s in active_seller_orders]
            refunded_by_so: dict[UUID, Decimal] = {}
            if active_so_ids:
                refund_rows = db.execute(
                    select(
                        Refund.seller_order_id,
                        func.coalesce(func.sum(Refund.amount), 0),
                    )
                    .where(
                        Refund.seller_order_id.in_(active_so_ids),
                        Refund.status == "processed",
                        Refund.is_orphaned_capture_refund.is_(False),
                    )
                    .group_by(Refund.seller_order_id)
                ).all()
                refunded_by_so = {
                    so_id: Decimal(str(amt))
                    for so_id, amt in refund_rows
                    if so_id is not None
                }

            active_required_total = sum(
                (
                    max(
                        Decimal("0.00"),
                        Decimal(str(s.total_amount))
                        - refunded_by_so.get(s.id, Decimal("0.00")),
                    )
                    for s in active_seller_orders
                ),
                Decimal("0.00"),
            )
            if net_paid < active_required_total:
                raise ValueError(
                    f"Cannot move seller order to {new_status}. "
                    f"Outstanding amount: {active_required_total - net_paid}"
                )

        allowed = SELLER_ORDER_TRANSITIONS.get(so.status, set())
        if new_status not in allowed:
            raise ValueError(
                f"Cannot change seller order status from {so.status} to {new_status}"
            )

        if new_status == "cancelled":
            will_cancel_entire_order = all(
                (s.id == so.id or s.status == "cancelled")
                for s in seller_orders
            )
            if will_cancel_entire_order:
                # Canonical lock order: acquire Payment locks before Inventory /
                # InventoryReservation locks only when full cancellation ends the
                # unpaid marketplace order.
                payments = lock_order_payments_for_update(db, order.id)
                if recalculate_order_payment_status(db, order) == "unpaid":
                    close_open_payments_on_locked_order(
                        db,
                        order=order,
                        payments=payments,
                        failure_source="order_cancelled",
                        failure_reason=LOCAL_CANCELLATION_FAILURE_REASON,
                    )

            release_reservations_for_seller_order(
                db, so.id, release_status="released"
            )

        prev_so_status = so.status
        prev_order_status = order.status
        so.status = new_status
        recalculate_marketplace_order_status(db, order, seller_orders)
        if new_status == "cancelled" and prev_so_status != "cancelled":
            notify_seller_order_cancelled_in_tx(db, so)
        if prev_order_status != "cancelled" and order.status == "cancelled":
            notify_order_cancelled_in_tx(db, order)
        db.commit()
        db.refresh(so)

        items = (
            db.query(OrderItem)
            .filter(OrderItem.seller_order_id == so.id)
            .all()
        )
        return _serialize_seller_order_detail(so, items)
    except Exception:
        db.rollback()
        raise

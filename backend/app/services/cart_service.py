import uuid

from decimal import Decimal
from uuid import UUID
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.cart import Cart
from app.models.cart_item import CartItem
from app.models.store import Store
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.inventory import Inventory


CART_EXPIRY_DAYS = 30


def _ensure_legacy_storefront_available(
    db: Session,
    business_id: UUID,
    store_id: UUID,
) -> Store:
    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
        )
        .first()
    )
    if not store:
        raise LookupError("Store not found")

    business = (
        db.query(Business)
        .filter(Business.id == business_id)
        .first()
    )
    if (
        not business
        or business.status != "active"
        or business.approval_status != "approved"
        or store.status != "active"
    ):
        raise PermissionError("Store is not available for transactions")

    return store


def create_cart(
    db: Session,
    business_id: UUID,
    store_id: UUID
):

    _ensure_legacy_storefront_available(db, business_id, store_id)

    cart = Cart(
        business_id=business_id,
        store_id=store_id,
        session_id=uuid.uuid4(),
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(
            days=CART_EXPIRY_DAYS
        )
    )

    db.add(cart)
    db.commit()
    db.refresh(cart)

    return cart


def get_active_cart(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    session_id: UUID
):

    cart = (
        db.query(Cart)
        .filter(
            Cart.business_id == business_id,
            Cart.store_id == store_id,
            Cart.session_id == session_id,
            Cart.status == "active"
        )
        .first()
    )

    if not cart:
        raise ValueError("Active cart not found")

    _ensure_legacy_storefront_available(db, business_id, store_id)

    expires_at = (
        cart.expires_at.replace(tzinfo=timezone.utc)
        if cart.expires_at.tzinfo is None
        else cart.expires_at
    )

    if expires_at <= datetime.now(timezone.utc):

        cart.status = "expired"

        db.commit()

        raise ValueError("Cart has expired")

    return cart


def get_available_variant(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    variant_id: UUID
):

    variant = (
        db.query(ProductVariant)
        .join(
            Product,
            Product.id == ProductVariant.product_id
        )
        .join(
            Store,
            Store.id == Product.store_id
        )
        .join(
            Business,
            Business.id == Product.business_id
        )
        .filter(
            ProductVariant.id == variant_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
            Store.business_id == business_id,
            Store.status == "active",
            Business.status == "active",
            Business.approval_status == "approved",
            Product.status == "active",
            ProductVariant.status == "active"
        )
        .first()
    )

    if not variant:
        raise ValueError(
            "Product variant not found or inactive"
        )

    return variant


def get_available_quantity(
    db: Session,
    variant_id: UUID
):

    inventory = (
        db.query(Inventory)
        .filter(
            Inventory.variant_id == variant_id
        )
        .first()
    )

    if not inventory:
        return 0

    return (
        inventory.quantity_on_hand
        - inventory.reserved_quantity
    )


def add_cart_item(
    db: Session,
    cart: Cart,
    variant_id: UUID,
    quantity: int
):

    try:

        variant = get_available_variant(
            db,
            cart.business_id,
            cart.store_id,
            variant_id
        )

        available_quantity = get_available_quantity(
            db,
            variant_id
        )

        existing_item = (
            db.query(CartItem)
            .filter(
                CartItem.cart_id == cart.id,
                CartItem.variant_id == variant_id
            )
            .first()
        )

        new_quantity = quantity

        if existing_item:
            new_quantity += existing_item.quantity

        if new_quantity > available_quantity:
            raise ValueError(
                "Insufficient available stock"
            )

        if existing_item:

            existing_item.quantity = new_quantity

        else:

            item = CartItem(
                cart_id=cart.id,
                variant_id=variant_id,
                quantity=quantity,
                unit_price=variant.price
            )

            db.add(item)

        db.commit()

        return get_cart_details(
            db,
            cart
        )

    except Exception:
        db.rollback()
        raise


def update_cart_item(
    db: Session,
    cart: Cart,
    item_id: UUID,
    quantity: int
):

    try:

        item = (
            db.query(CartItem)
            .filter(
                CartItem.id == item_id,
                CartItem.cart_id == cart.id
            )
            .first()
        )

        if not item:
            raise ValueError("Cart item not found")

        available_quantity = get_available_quantity(
            db,
            item.variant_id
        )

        if quantity > available_quantity:
            raise ValueError(
                "Insufficient available stock"
            )

        item.quantity = quantity

        db.commit()

        return get_cart_details(
            db,
            cart
        )

    except Exception:
        db.rollback()
        raise


def remove_cart_item(
    db: Session,
    cart: Cart,
    item_id: UUID
):

    item = (
        db.query(CartItem)
        .filter(
            CartItem.id == item_id,
            CartItem.cart_id == cart.id
        )
        .first()
    )

    if not item:
        raise ValueError("Cart item not found")

    db.delete(item)

    db.commit()

    return get_cart_details(
        db,
        cart
    )


def get_cart_details(
    db: Session,
    cart: Cart
):
    """Return deterministically ordered cart items with batch-loaded seller/product/availability metadata (no N+1)."""
    items = (
        db.query(CartItem)
        .filter(CartItem.cart_id == cart.id)
        .order_by(CartItem.created_at.asc(), CartItem.id.asc())
        .all()
    )

    variant_ids = [item.variant_id for item in items]
    meta_by_variant: dict[UUID, tuple[ProductVariant, Product, Store, Business]] = {}
    inv_by_variant: dict[UUID, Inventory] = {}
    if variant_ids:
        rows = (
            db.query(ProductVariant, Product, Store, Business)
            .join(Product, Product.id == ProductVariant.product_id)
            .join(Store, Store.id == Product.store_id)
            .join(Business, Business.id == Product.business_id)
            .filter(ProductVariant.id.in_(variant_ids))
            .all()
        )
        meta_by_variant = {v.id: (v, p, s, b) for v, p, s, b in rows}

        invs = (
            db.query(Inventory)
            .filter(Inventory.variant_id.in_(variant_ids))
            .all()
        )
        inv_by_variant = {inv.variant_id: inv for inv in invs}

    response_items = []
    subtotal = Decimal("0.00")

    for item in items:
        line_total = item.unit_price * item.quantity
        subtotal += line_total

        meta = meta_by_variant.get(item.variant_id)
        inv = inv_by_variant.get(item.variant_id)
        avail_qty = (
            max(0, inv.quantity_on_hand - inv.reserved_quantity)
            if inv is not None
            else 0
        )

        is_available = True
        unavailable_reason = None
        price_changed = False
        current_unit_price = item.unit_price
        product_id = None
        product_name = None
        variant_name = None
        sku = None
        business_name = None
        business_slug = None
        store_name = None

        if meta is None:
            is_available = False
            unavailable_reason = "Product variant no longer exists"
        else:
            variant, product, store, business = meta
            product_id = product.id
            product_name = product.name
            variant_name = variant.name
            sku = variant.sku
            business_name = business.name
            business_slug = business.slug
            store_name = store.name
            current_unit_price = variant.price
            price_changed = variant.price != item.unit_price

            if business.status != "active" or business.approval_status != "approved":
                is_available = False
                unavailable_reason = "Seller is no longer active or approved"
            elif store.status != "active":
                is_available = False
                unavailable_reason = "Store is inactive"
            elif product.status != "active":
                is_available = False
                unavailable_reason = "Product is no longer available"
            elif variant.status != "active":
                is_available = False
                unavailable_reason = "Variant is no longer available"
            elif business.currency.upper() != cart.currency.upper():
                is_available = False
                unavailable_reason = f"Currency mismatch: expected {cart.currency}"
            elif avail_qty < item.quantity:
                is_available = False
                unavailable_reason = (
                    f"Insufficient stock (available: {avail_qty}, requested: {item.quantity})"
                )

        response_items.append({
            "id": item.id,
            "variant_id": item.variant_id,
            "business_id": item.business_id,
            "store_id": item.store_id,
            "product_id": product_id,
            "product_name": product_name,
            "variant_name": variant_name,
            "sku": sku,
            "business_name": business_name,
            "business_slug": business_slug,
            "store_name": store_name,
            "quantity": item.quantity,
            "unit_price": item.unit_price,
            "line_total": line_total,
            "available_quantity": avail_qty,
            "is_available": is_available,
            "unavailable_reason": unavailable_reason,
            "price_changed": price_changed,
            "current_unit_price": current_unit_price,
        })

    return {
        "id": cart.id,
        "business_id": cart.business_id,
        "store_id": cart.store_id,
        "customer_id": cart.customer_id,
        "session_id": cart.session_id,
        "status": cart.status,
        "currency": cart.currency,
        "expires_at": cart.expires_at,
        "items": response_items,
        "subtotal": subtotal,
        "created_at": cart.created_at,
        "updated_at": cart.updated_at
    }


def preview_marketplace_cart(
    db: Session,
    *,
    cart: Cart,
    country_code: str,
    region: str | None = None,
    discount_by_business: dict[UUID, Decimal] | None = None,
) -> dict:
    """Read-only shipping and tax preview for an active marketplace cart.

    Reuses `shipping_tax_service.calculate_marketplace_totals` verbatim without mutating
    cart items, reserving inventory, creating orders/payments, or persisting snapshots.
    """
    from app.services.shipping_tax_service import (
        OrderLineInput,
        SellerOrderPricingInput,
        ZERO_MONEY,
        calculate_marketplace_totals,
    )

    items = (
        db.query(CartItem)
        .filter(CartItem.cart_id == cart.id)
        .order_by(CartItem.variant_id.asc(), CartItem.id.asc())
        .all()
    )
    if not items:
        raise ValueError("Cannot preview an empty cart")

    cart_currency = (cart.currency or "INR").strip().upper()
    seller_groups: dict[UUID, dict] = {}
    line_meta: dict[str, dict] = {}

    for item in items:
        row = (
            db.query(ProductVariant, Product, Store, Business)
            .join(Product, Product.id == ProductVariant.product_id)
            .join(Store, Store.id == Product.store_id)
            .join(Business, Business.id == Product.business_id)
            .filter(ProductVariant.id == item.variant_id)
            .first()
        )
        if row is None:
            raise ValueError("A product in your cart is no longer available")
        variant, product, store, business = row

        if (
            business.status != "active"
            or business.approval_status != "approved"
            or store.status != "active"
            or product.status != "active"
            or variant.status != "active"
        ):
            raise ValueError("A product in your cart is no longer available")

        if business.currency.upper() != cart_currency:
            raise ValueError(
                f"Currency mismatch for {variant.sku}: expected {cart_currency}"
            )

        line_total = (variant.price * item.quantity).quantize(Decimal("0.01"))
        line_key = str(item.id)
        group = seller_groups.setdefault(
            business.id,
            {
                "business": business,
                "store": store,
                "lines": [],
            },
        )
        group["lines"].append(
            OrderLineInput(
                line_key=line_key,
                line_total=line_total,
                tax_class=product.tax_class or "standard",
            )
        )
        line_meta[line_key] = {
            "variant_id": variant.id,
            "product_id": product.id,
            "product_name": product.name,
            "sku": variant.sku,
            "tax_class": (product.tax_class or "standard").strip().lower(),
            "quantity": item.quantity,
            "unit_price": variant.price,
        }

    discounts = discount_by_business or {}
    seller_inputs = [
        SellerOrderPricingInput(
            business_id=biz_id,
            currency=grp["business"].currency.upper(),
            lines=grp["lines"],
            discount_amount=discounts.get(biz_id, ZERO_MONEY),
        )
        for biz_id, grp in seller_groups.items()
    ]

    pricing = calculate_marketplace_totals(
        db,
        seller_inputs=seller_inputs,
        expected_currency=cart_currency,
        country_code=country_code,
        region=region,
    )

    seller_order_responses = []
    for so_res in pricing.seller_orders:
        grp = seller_groups[so_res.business_id]
        ship_snap = so_res.shipping_rule_snapshot
        ship_source = ship_snap.get("source", "fallback_zero")
        tax_source = so_res.tax_snapshot.get("source", "fallback_zero")
        threshold_raw = ship_snap.get("free_shipping_threshold")

        item_responses = []
        for ln in so_res.lines:
            meta = line_meta[ln.line_key]
            ln_source = ln.tax_snapshot.get("source", "fallback_zero")
            item_responses.append(
                {
                    "variant_id": meta["variant_id"],
                    "product_id": meta["product_id"],
                    "product_name": meta["product_name"],
                    "sku": meta["sku"],
                    "tax_class": meta["tax_class"],
                    "quantity": meta["quantity"],
                    "unit_price": meta["unit_price"],
                    "line_total": ln.line_total,
                    "allocated_discount": ln.allocated_discount,
                    "taxable_amount": ln.taxable_amount,
                    "tax_rate": ln.tax_rate,
                    "tax_amount": ln.tax_amount,
                    "tax_name": ln.tax_snapshot.get("tax_name"),
                    "tax_source": ln_source,
                    "fallback_used": ln_source == "fallback_zero",
                }
            )

        seller_order_responses.append(
            {
                "business_id": so_res.business_id,
                "business_name": grp["business"].name,
                "store_id": grp["store"].id,
                "store_name": grp["store"].name,
                "currency": so_res.currency,
                "subtotal": so_res.subtotal,
                "discount_amount": so_res.discount_amount,
                "shipping_fee": so_res.shipping_fee,
                "tax_amount": so_res.tax_amount,
                "estimated_total": so_res.total_amount,
                "shipping_source": ship_source,
                "shipping_fallback_used": ship_source == "fallback_zero",
                "free_shipping_applied": bool(ship_snap.get("free_shipping_applied", False)),
                "free_shipping_threshold": (
                    Decimal(threshold_raw) if threshold_raw is not None else None
                ),
                "tax_source": tax_source,
                "tax_fallback_used": tax_source in {"fallback_zero", "mixed"},
                "items": item_responses,
            }
        )

    return {
        "is_preview": True,
        "currency": pricing.currency,
        "country_code": pricing.tax_snapshot.get("country_code"),
        "region": pricing.tax_snapshot.get("region"),
        "subtotal": pricing.subtotal,
        "discount_amount": pricing.discount_amount,
        "shipping_fee": pricing.shipping_fee,
        "tax_amount": pricing.tax_amount,
        "estimated_total": pricing.total_amount,
        "shipping_fallback_used": any(
            s["shipping_fallback_used"] for s in seller_order_responses
        ),
        "tax_fallback_used": any(
            s["tax_fallback_used"] for s in seller_order_responses
        ),
        "seller_orders": seller_order_responses,
    }


def create_marketplace_cart(
    db: Session,
    *,
    customer_id: UUID | None = None,
    currency: str = "INR",
) -> Cart:
    """Create a marketplace-wide cart supporting items from multiple approved sellers."""
    cart = Cart(
        business_id=None,
        store_id=None,
        customer_id=customer_id,
        session_id=uuid.uuid4(),
        status="active",
        currency=currency.upper(),
        expires_at=datetime.now(timezone.utc) + timedelta(days=CART_EXPIRY_DAYS),
    )
    db.add(cart)
    db.commit()
    db.refresh(cart)
    return cart


def get_active_marketplace_cart(
    db: Session,
    *,
    session_id: UUID,
    customer_id: UUID | None = None,
) -> Cart:
    """Load an active marketplace cart by session_id, enforcing ownership if customer-bound."""
    cart = (
        db.query(Cart)
        .filter(
            Cart.business_id.is_(None),
            Cart.store_id.is_(None),
            Cart.session_id == session_id,
            Cart.status == "active",
        )
        .first()
    )
    if not cart:
        raise ValueError("Active cart not found")

    expires_at = (
        cart.expires_at.replace(tzinfo=timezone.utc)
        if cart.expires_at.tzinfo is None
        else cart.expires_at
    )
    if expires_at <= datetime.now(timezone.utc):
        cart.status = "expired"
        db.commit()
        raise ValueError("Cart has expired")

    if cart.customer_id is not None:
        if customer_id is not None and cart.customer_id != customer_id:
            raise PermissionError("Cart belongs to another customer")
    elif customer_id is not None:
        # Associate anonymous guest cart with the authenticated customer
        cart.customer_id = customer_id
        db.commit()
        db.refresh(cart)

    return cart


def get_available_marketplace_variant(
    db: Session,
    variant_id: UUID,
) -> tuple[ProductVariant, Product, Store, Business]:
    """Resolve a purchasable variant from an active, approved marketplace seller."""
    row = (
        db.query(ProductVariant, Product, Store, Business)
        .join(Product, Product.id == ProductVariant.product_id)
        .join(Store, Store.id == Product.store_id)
        .join(Business, Business.id == Product.business_id)
        .filter(
            ProductVariant.id == variant_id,
            ProductVariant.status == "active",
            Product.status == "active",
            Store.status == "active",
            Business.status == "active",
            Business.approval_status == "approved",
        )
        .first()
    )
    if not row:
        raise ValueError("Product variant not found or seller not approved")
    return row


def add_marketplace_cart_item(
    db: Session,
    cart: Cart,
    variant_id: UUID,
    quantity: int,
) -> dict:
    """Add an approved seller's variant to a multi-seller marketplace cart, refreshing price authoritatively."""
    try:
        locked_cart = db.execute(
            select(Cart).where(Cart.id == cart.id).with_for_update()
        ).scalar_one_or_none()
        if locked_cart is None or locked_cart.status != "active":
            raise ValueError("Active cart not found")

        variant, product, store, business = get_available_marketplace_variant(
            db, variant_id
        )
        if business.currency.upper() != locked_cart.currency.upper():
            raise ValueError(
                f"Currency mismatch: cart uses {locked_cart.currency}, seller uses {business.currency}"
            )

        available_quantity = get_available_quantity(db, variant_id)
        existing_item = (
            db.query(CartItem)
            .filter(
                CartItem.cart_id == locked_cart.id,
                CartItem.variant_id == variant_id,
            )
            .first()
        )
        new_quantity = quantity + (existing_item.quantity if existing_item else 0)
        if new_quantity > 1000:
            raise ValueError("Quantity cannot exceed 1000")
        if new_quantity > available_quantity:
            raise ValueError("Insufficient available stock")

        if existing_item:
            existing_item.quantity = new_quantity
            existing_item.unit_price = variant.price
        else:
            db.add(
                CartItem(
                    cart_id=locked_cart.id,
                    variant_id=variant_id,
                    business_id=product.business_id,
                    store_id=product.store_id,
                    quantity=quantity,
                    unit_price=variant.price,
                )
            )
        db.commit()
        db.refresh(locked_cart)
        return get_cart_details(db, locked_cart)
    except Exception:
        db.rollback()
        raise


def update_marketplace_cart_item(
    db: Session,
    cart: Cart,
    item_id: UUID,
    quantity: int,
) -> dict:
    """Update quantity on a marketplace cart item while revalidating availability and refreshing price."""
    if quantity < 1 or quantity > 1000:
        raise ValueError("Quantity must be between 1 and 1000")
    try:
        locked_cart = db.execute(
            select(Cart).where(Cart.id == cart.id).with_for_update()
        ).scalar_one_or_none()
        if locked_cart is None or locked_cart.status != "active":
            raise ValueError("Active cart not found")

        item = (
            db.query(CartItem)
            .filter(
                CartItem.id == item_id,
                CartItem.cart_id == locked_cart.id,
            )
            .first()
        )
        if not item:
            raise ValueError("Cart item not found")

        variant, product, store, business = get_available_marketplace_variant(
            db, item.variant_id
        )
        if business.currency.upper() != locked_cart.currency.upper():
            raise ValueError(
                f"Currency mismatch: cart uses {locked_cart.currency}, seller uses {business.currency}"
            )

        available_quantity = get_available_quantity(db, item.variant_id)
        if quantity > available_quantity:
            raise ValueError("Insufficient available stock")

        item.quantity = quantity
        item.unit_price = variant.price
        item.business_id = product.business_id
        item.store_id = product.store_id
        db.commit()
        db.refresh(locked_cart)
        return get_cart_details(db, locked_cart)
    except Exception:
        db.rollback()
        raise


def get_latest_customer_marketplace_cart(
    db: Session,
    *,
    customer_id: UUID,
) -> Cart:
    """Return the authenticated customer's latest active unexpired marketplace cart."""
    now = datetime.now(timezone.utc)
    carts = (
        db.query(Cart)
        .filter(
            Cart.business_id.is_(None),
            Cart.store_id.is_(None),
            Cart.customer_id == customer_id,
            Cart.status == "active",
        )
        .order_by(Cart.updated_at.desc(), Cart.id.desc())
        .all()
    )
    for cart in carts:
        expires_at = (
            cart.expires_at.replace(tzinfo=timezone.utc)
            if cart.expires_at.tzinfo is None
            else cart.expires_at
        )
        if expires_at <= now:
            cart.status = "expired"
            continue
        db.commit()
        return cart
    db.commit()
    raise ValueError("Active cart not found")


def merge_guest_cart_into_customer_cart(
    db: Session,
    *,
    guest_session_id: UUID,
    customer_id: UUID,
) -> dict:
    """
    Safely and idempotently merge an anonymous guest marketplace cart into the
    authenticated customer's active marketplace cart.

    Locks both Cart rows in deterministic Cart.id ASC order to prevent deadlocks.
    Validates seller/store/product/variant availability, currency compatibility,
    and stock, refreshing prices authoritatively from ProductVariant records.
    """
    try:
        guest_hint = (
            db.query(Cart.id, Cart.customer_id, Cart.status)
            .filter(
                Cart.business_id.is_(None),
                Cart.store_id.is_(None),
                Cart.session_id == guest_session_id,
            )
            .first()
        )
        if guest_hint is None:
            raise ValueError("Guest cart not found")

        if guest_hint.customer_id is not None and guest_hint.customer_id != customer_id:
            raise PermissionError("Cart belongs to another customer")

        customer_hint = (
            db.query(Cart.id)
            .filter(
                Cart.business_id.is_(None),
                Cart.store_id.is_(None),
                Cart.customer_id == customer_id,
                Cart.status == "active",
                Cart.id != guest_hint.id,
            )
            .order_by(Cart.updated_at.desc(), Cart.id.desc())
            .first()
        )

        lock_ids = sorted(
            {cid for cid in (guest_hint.id, customer_hint.id if customer_hint else None) if cid is not None}
        )
        locked_carts = {
            c.id: c
            for c in db.execute(
                select(Cart)
                .where(Cart.id.in_(lock_ids))
                .order_by(Cart.id.asc())
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            .scalars()
            .all()
        }

        guest_cart = locked_carts.get(guest_hint.id)
        if guest_cart is None:
            raise ValueError("Guest cart not found")
        if guest_cart.customer_id is not None and guest_cart.customer_id != customer_id:
            raise PermissionError("Cart belongs to another customer")

        target_cart = locked_carts.get(customer_hint.id) if customer_hint else None
        now = datetime.now(timezone.utc)

        # Idempotent repeated merge: guest cart already merged into this customer's cart
        if guest_cart.status == "merged" and guest_cart.customer_id == customer_id:
            if target_cart is not None:
                details = get_cart_details(db, target_cart)
                return {**details, "merged_items": 0, "price_refreshed_items": 0, "skipped_items": []}
            # No separate active cart exists; return customer's latest active cart if any
            raise ValueError("Active cart not found")

        if guest_cart.status != "active":
            raise ValueError("Guest cart is no longer active")

        guest_exp = (
            guest_cart.expires_at.replace(tzinfo=timezone.utc)
            if guest_cart.expires_at.tzinfo is None
            else guest_cart.expires_at
        )
        if guest_exp <= now:
            guest_cart.status = "expired"
            db.commit()
            raise ValueError("Guest cart has expired")

        # If guest cart already belongs to this customer and there is no other active cart, idempotent no-op
        if guest_cart.customer_id == customer_id and target_cart is None:
            details = get_cart_details(db, guest_cart)
            return {**details, "merged_items": 0, "price_refreshed_items": 0, "skipped_items": []}

        # If customer has no existing active cart, claim the guest cart and refresh prices safely
        if target_cart is None:
            guest_cart.customer_id = customer_id
            items = (
                db.query(CartItem)
                .filter(CartItem.cart_id == guest_cart.id)
                .order_by(CartItem.variant_id.asc())
                .all()
            )
            price_refreshed = 0
            for item in items:
                row = (
                    db.query(ProductVariant, Product, Store, Business)
                    .join(Product, Product.id == ProductVariant.product_id)
                    .join(Store, Store.id == Product.store_id)
                    .join(Business, Business.id == Product.business_id)
                    .filter(
                        ProductVariant.id == item.variant_id,
                        ProductVariant.status == "active",
                        Product.status == "active",
                        Store.status == "active",
                        Business.status == "active",
                        Business.approval_status == "approved",
                    )
                    .first()
                )
                if row is not None:
                    variant, product, _, _ = row
                    if item.unit_price != variant.price:
                        item.unit_price = variant.price
                        price_refreshed += 1
                    item.business_id = product.business_id
                    item.store_id = product.store_id
            db.commit()
            db.refresh(guest_cart)
            details = get_cart_details(db, guest_cart)
            return {
                **details,
                "merged_items": len(items),
                "price_refreshed_items": price_refreshed,
                "skipped_items": [],
            }

        # Both carts exist: validate currency compatibility
        if guest_cart.currency.upper() != target_cart.currency.upper():
            raise ValueError(
                f"Currency mismatch: customer cart uses {target_cart.currency}, "
                f"guest cart uses {guest_cart.currency}"
            )

        guest_items = (
            db.query(CartItem)
            .filter(CartItem.cart_id == guest_cart.id)
            .order_by(CartItem.variant_id.asc())
            .all()
        )
        target_items = {
            ci.variant_id: ci
            for ci in db.query(CartItem)
            .filter(CartItem.cart_id == target_cart.id)
            .all()
        }

        merged_count = 0
        price_refreshed = 0
        skipped: list[dict] = []

        for g_item in guest_items:
            row = (
                db.query(ProductVariant, Product, Store, Business)
                .join(Product, Product.id == ProductVariant.product_id)
                .join(Store, Store.id == Product.store_id)
                .join(Business, Business.id == Product.business_id)
                .filter(
                    ProductVariant.id == g_item.variant_id,
                    ProductVariant.status == "active",
                    Product.status == "active",
                    Store.status == "active",
                    Business.status == "active",
                    Business.approval_status == "approved",
                )
                .first()
            )
            if row is None:
                skipped.append({
                    "variant_id": g_item.variant_id,
                    "reason": "Product variant or seller is no longer available",
                    "requested_quantity": g_item.quantity,
                    "applied_quantity": 0,
                })
                continue
            variant, product, _, business = row
            if business.currency.upper() != target_cart.currency.upper():
                skipped.append({
                    "variant_id": g_item.variant_id,
                    "reason": f"Currency mismatch: expected {target_cart.currency}",
                    "requested_quantity": g_item.quantity,
                    "applied_quantity": 0,
                })
                continue

            avail_qty = get_available_quantity(db, g_item.variant_id)
            existing = target_items.get(g_item.variant_id)
            existing_qty = existing.quantity if existing is not None else 0
            desired_qty = existing_qty + g_item.quantity
            capped_qty = min(desired_qty, avail_qty, 1000)

            if capped_qty <= existing_qty:
                skipped.append({
                    "variant_id": g_item.variant_id,
                    "reason": "Insufficient available stock to merge additional units",
                    "requested_quantity": g_item.quantity,
                    "applied_quantity": 0,
                })
                continue

            applied = capped_qty - existing_qty
            if applied < g_item.quantity:
                skipped.append({
                    "variant_id": g_item.variant_id,
                    "reason": "Partially merged due to available stock or quantity limit",
                    "requested_quantity": g_item.quantity,
                    "applied_quantity": applied,
                })

            if existing is not None:
                if existing.unit_price != variant.price:
                    price_refreshed += 1
                existing.quantity = capped_qty
                existing.unit_price = variant.price
                existing.business_id = product.business_id
                existing.store_id = product.store_id
            else:
                if g_item.unit_price != variant.price:
                    price_refreshed += 1
                new_item = CartItem(
                    cart_id=target_cart.id,
                    variant_id=g_item.variant_id,
                    business_id=product.business_id,
                    store_id=product.store_id,
                    quantity=applied,
                    unit_price=variant.price,
                )
                db.add(new_item)
                target_items[g_item.variant_id] = new_item
            merged_count += 1

        guest_cart.customer_id = customer_id
        guest_cart.status = "merged"
        db.commit()
        db.refresh(target_cart)
        details = get_cart_details(db, target_cart)
        return {
            **details,
            "merged_items": merged_count,
            "price_refreshed_items": price_refreshed,
            "skipped_items": skipped,
        }
    except Exception:
        db.rollback()
        raise
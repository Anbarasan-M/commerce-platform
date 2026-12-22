import uuid

from decimal import Decimal
from uuid import UUID
from datetime import datetime, timedelta, timezone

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

    items = (
        db.query(CartItem)
        .filter(
            CartItem.cart_id == cart.id
        )
        .all()
    )

    response_items = []

    subtotal = Decimal("0.00")

    for item in items:

        line_total = (
            item.unit_price * item.quantity
        )

        subtotal += line_total

        response_items.append({
            "id": item.id,
            "variant_id": item.variant_id,
            "business_id": item.business_id,
            "store_id": item.store_id,
            "quantity": item.quantity,
            "unit_price": item.unit_price,
            "line_total": line_total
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
    """Add an approved seller's variant to a multi-seller marketplace cart."""
    try:
        variant, product, store, business = get_available_marketplace_variant(
            db, variant_id
        )
        if business.currency.upper() != cart.currency.upper():
            raise ValueError(
                f"Currency mismatch: cart uses {cart.currency}, seller uses {business.currency}"
            )

        available_quantity = get_available_quantity(db, variant_id)
        existing_item = (
            db.query(CartItem)
            .filter(
                CartItem.cart_id == cart.id,
                CartItem.variant_id == variant_id,
            )
            .first()
        )
        new_quantity = quantity + (existing_item.quantity if existing_item else 0)
        if new_quantity > available_quantity:
            raise ValueError("Insufficient available stock")

        if existing_item:
            existing_item.quantity = new_quantity
        else:
            db.add(
                CartItem(
                    cart_id=cart.id,
                    variant_id=variant_id,
                    business_id=product.business_id,
                    store_id=product.store_id,
                    quantity=quantity,
                    unit_price=variant.price,
                )
            )
        db.commit()
        return get_cart_details(db, cart)
    except Exception:
        db.rollback()
        raise
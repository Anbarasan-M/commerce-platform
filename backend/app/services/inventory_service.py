from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement


def validate_variant(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID
):

    variant = (
        db.query(ProductVariant)
        .join(Product, Product.id == ProductVariant.product_id)
        .filter(
            ProductVariant.id == variant_id,
            ProductVariant.product_id == product_id,
            Product.id == product_id,
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.status.in_(("draft", "active")),
            ProductVariant.status == "active"
        )
        .first()
    )

    if not variant:
        raise ValueError("Product variant not found")

    return variant


def get_inventory(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID
):

    validate_variant(
        db,
        business_id,
        store_id,
        product_id,
        variant_id
    )

    inventory = (
        db.query(Inventory)
        .filter(Inventory.variant_id == variant_id)
        .first()
    )

    if not inventory:
        return {
            "id": None,
            "variant_id": variant_id,
            "quantity_on_hand": 0,
            "reserved_quantity": 0,
            "available_quantity": 0
        }

    return {
        "id": inventory.id,
        "variant_id": inventory.variant_id,
        "quantity_on_hand": inventory.quantity_on_hand,
        "reserved_quantity": inventory.reserved_quantity,
        "available_quantity": (
            inventory.quantity_on_hand - inventory.reserved_quantity
        )
    }


def adjust_inventory(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID,
    quantity_change: int,
    reason: str
):

    try:

        validate_variant(
            db,
            business_id,
            store_id,
            product_id,
            variant_id
        )

        # Create the inventory row if it does not exist.
        # ON CONFLICT prevents duplicate rows during concurrent creation.

        values = {
            "variant_id": variant_id,
            "quantity_on_hand": 0,
            "reserved_quantity": 0
        }

        dialect = db.get_bind().dialect.name

        if dialect == "postgresql":
            statement = (
                pg_insert(Inventory)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["variant_id"]
                )
            )

        elif dialect == "sqlite":
            statement = (
                sqlite_insert(Inventory)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["variant_id"]
                )
            )

        else:
            raise RuntimeError(
                f"Unsupported database dialect: {dialect}"
            )

        db.execute(statement)

        # Lock the inventory row while adjusting its balance.
        inventory = (
            db.query(Inventory)
            .filter(Inventory.variant_id == variant_id)
            .with_for_update()
            .one()
        )

        new_quantity = (
            inventory.quantity_on_hand + quantity_change
        )

        if new_quantity < inventory.reserved_quantity:
            raise ValueError(
                "Adjustment would make available stock negative"
            )

        if new_quantity < 0:
            raise ValueError(
                "Insufficient stock"
            )

        inventory.quantity_on_hand = new_quantity

        movement = InventoryMovement(
            inventory_id=inventory.id,
            movement_type="adjustment",
            quantity_change=quantity_change,
            quantity_after=new_quantity,
            reason=reason.strip()
        )

        db.add(movement)

        # Both the balance and movement history are committed together.
        db.commit()

        db.refresh(inventory)

        return {
            "id": inventory.id,
            "variant_id": inventory.variant_id,
            "quantity_on_hand": inventory.quantity_on_hand,
            "reserved_quantity": inventory.reserved_quantity,
            "available_quantity": (
                inventory.quantity_on_hand -
                inventory.reserved_quantity
            )
        }

    except Exception:
        db.rollback()
        raise


def get_inventory_movements(
    db: Session,
    business_id: UUID,
    store_id: UUID,
    product_id: UUID,
    variant_id: UUID
):

    validate_variant(
        db,
        business_id,
        store_id,
        product_id,
        variant_id
    )

    inventory = (
        db.query(Inventory)
        .filter(Inventory.variant_id == variant_id)
        .first()
    )

    if not inventory:
        return []

    movements = (
        db.query(InventoryMovement)
        .filter(
            InventoryMovement.inventory_id == inventory.id
        )
        .order_by(
            InventoryMovement.created_at.desc()
        )
        .all()
    )

    return movements
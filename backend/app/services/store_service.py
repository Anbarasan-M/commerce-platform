from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models.business_membership import BusinessMembership
from app.models.store import Store
from app.models.user import User
from app.schemas.store import StoreCreate, StoreUpdate


# CREATE STORE
def create_store(
    db: Session,
    store_data: StoreCreate,
    business_id
) -> Store:

    # Check whether this business already has a store
    existing_store = db.query(Store).filter(
        Store.business_id == business_id
    ).first()

    if existing_store:
        raise ValueError("This business already has a store")

    # Normalize slug
    slug = store_data.slug.strip().lower()

    if not slug:
        raise ValueError("Store slug cannot be empty")

    # Check slug uniqueness
    existing_slug = db.query(Store).filter(
        Store.slug == slug
    ).first()

    if existing_slug:
        raise ValueError("This store slug is already taken")

    store = Store(
        business_id=business_id,
        name=store_data.name,
        slug=slug,
        description=store_data.description,
        logo_url=store_data.logo_url,
        banner_url=store_data.banner_url,
        status="active"
    )

    try:
        db.add(store)
        db.commit()
        db.refresh(store)

    except IntegrityError:
        db.rollback()
        raise ValueError(
            "A store already exists for this business or the slug is taken"
        )

    except Exception:
        db.rollback()
        raise

    return store


# GET STORE
def get_business_store(
    db: Session,
    business_id,
    store_id
) -> Store | None:

    store = db.query(Store).filter(
        Store.id == store_id,
        Store.business_id == business_id
    ).first()

    return store


# UPDATE STORE
def update_business_store(
    db: Session,
    business_id,
    store_id,
    store_data: StoreUpdate
) -> Store:

    # Find the specific store belonging to this business
    store = db.query(Store).filter(
        Store.id == store_id,
        Store.business_id == business_id
    ).first()

    if store is None:
        raise ValueError("Store not found")

    # Get only fields supplied by the client
    update_data = store_data.model_dump(exclude_unset=True)

    # Validate name
    if "name" in update_data:
        if update_data["name"] is None or not update_data["name"].strip():
            raise ValueError("Store name cannot be empty")

        update_data["name"] = update_data["name"].strip()

    # Validate and normalize slug
    if "slug" in update_data:
        if update_data["slug"] is None or not update_data["slug"].strip():
            raise ValueError("Store slug cannot be empty")

        update_data["slug"] = update_data["slug"].strip().lower()

        # Check whether another store uses this slug
        existing_slug = db.query(Store).filter(
            Store.slug == update_data["slug"],
            Store.id != store.id
        ).first()

        if existing_slug:
            raise ValueError("This store slug is already taken")

    try:
        # Apply updates dynamically
        for field, value in update_data.items():
            setattr(store, field, value)

        db.commit()
        db.refresh(store)

    except IntegrityError:
        db.rollback()
        raise ValueError("Store slug is already taken")

    except Exception:
        db.rollback()
        raise

    return store

def get_business_stores(db: Session, business_id):
    stores = (
        db.query(Store)
        .filter(Store.business_id == business_id)
        .all()
    )

    return stores

def deactivate_store(db: Session, business_id, store_id) -> Store:

    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id
        )
        .first()
    )

    if not store:
        raise ValueError("Store not found")

    if store.status == "inactive":
        raise ValueError("Store is already inactive")

    try:
        store.status = "inactive"

        db.commit()
        db.refresh(store)

    except Exception:
        db.rollback()
        raise

    return store


def list_business_staff(db: Session, *, business_id) -> list[dict]:
    """Return read-only safe staff/member projections strictly scoped to one business."""
    rows = (
        db.query(BusinessMembership, User)
        .join(User, User.id == BusinessMembership.user_id)
        .filter(BusinessMembership.business_id == business_id)
        .order_by(
            BusinessMembership.role.asc(),
            User.first_name.asc(),
            BusinessMembership.id.asc(),
        )
        .all()
    )
    return [
        {
            "membership_id": membership.id,
            "user_id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "role": membership.role,
            "status": membership.status,
        }
        for membership, user in rows
    ]
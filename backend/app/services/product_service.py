from sqlalchemy.orm import Session, selectinload
from sqlalchemy.exc import IntegrityError
# from sqlalchemy.orm import 

from app.models.product import Product
from app.models.category import Category
from app.models.store import Store
from app.models.business import Business
from app.schemas.product import ProductCreate
from math import ceil

def create_product(
    db: Session,
    product_data: ProductCreate,
    business_id,
    store_id
) -> Product:

    # Validate store ownership and status
    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active"
        )
        .first()
    )

    if store is None:
        raise ValueError("Store not found or inactive")

    # Normalize product details
    name = product_data.name.strip()
    slug = product_data.slug.strip().lower()

    if not name:
        raise ValueError("Product name cannot be empty")

    if not slug:
        raise ValueError("Product slug cannot be empty")

    # Check product slug uniqueness within the store
    existing_product = (
        db.query(Product)
        .filter(
            Product.store_id == store_id,
            Product.slug == slug
        )
        .first()
    )

    if existing_product:
        raise ValueError("A product with this slug already exists")

    # Validate category ownership
    categories = []

    if product_data.category_ids:
        category_ids = set(product_data.category_ids)

        categories = (
            db.query(Category)
            .filter(
                Category.id.in_(category_ids),
                Category.business_id == business_id,
                Category.status == "active"
            )
            .all()
        )

        if len(categories) != len(category_ids):
            raise ValueError("One or more categories are invalid")

    # Create product
    product = Product(
        business_id=business_id,
        store_id=store_id,
        name=name,
        slug=slug,
        description=product_data.description,
        brand=product_data.brand,
        status="draft",
        categories=categories
    )

    try:
        db.add(product)
        db.commit()
        db.refresh(product)

    except IntegrityError:
        db.rollback()
        raise ValueError(
            "Product could not be created. Check the product slug."
        )

    except Exception:
        db.rollback()
        raise

    return product

def get_business_products(
    db: Session,
    business_id,
    store_id,
    page: int = 1,
    page_size: int = 10,
    category_id=None,
    search: str | None = None
):
    # Validate store ownership and status
    store = (
        db.query(Store)
        .filter(
            Store.id == store_id,
            Store.business_id == business_id,
            Store.status == "active"
        )
        .first()
    )

    if store is None:
        raise ValueError("Store not found or inactive")

    # Base query: only products belonging to this store and business
    query = db.query(Product).filter(
        Product.business_id == business_id,
        Product.store_id == store_id,
        Product.status != "inactive"
    )

    # Filter by category
    if category_id:
        category = (
            db.query(Category)
            .filter(
                Category.id == category_id,
                Category.business_id == business_id,
                Category.status == "active"
            )
            .first()
        )

        if category is None:
            raise ValueError("Invalid category")

        query = query.filter(
            Product.categories.any(Category.id == category_id)
        )

    # Search by product name
    if search:
        query = query.filter(
            Product.name.ilike(f"%{search.strip()}%")
        )

    # Calculate total matching products
    total = query.count()

    # Calculate pagination
    total_pages = ceil(total / page_size) if total else 0

    products = (
        query
        .options(selectinload(Product.categories))
        .order_by(Product.name, Product.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "items": products,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }

def get_product_by_id(
    db: Session,
    business_id,
    store_id,
    product_id
) -> Product:

    product = (
        db.query(Product)
        .options(selectinload(Product.categories))
        .filter(
            Product.business_id == business_id,
            Product.store_id == store_id,
            Product.id == product_id
        )
        .first()
    )

    if product is None:
        raise ValueError("Product not found")

    return product
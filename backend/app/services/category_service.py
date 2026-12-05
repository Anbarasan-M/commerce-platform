from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models.category import Category
from app.schemas.category import CategoryCreate


def create_category(
    db: Session,
    category_data: CategoryCreate,
    business_id
) -> Category:

    name = category_data.name.strip()
    slug = category_data.slug.strip().lower()

    if not name or not slug:
        raise ValueError("Category name and slug cannot be empty")

    # Check whether the slug already exists in this business
    existing_category = (
        db.query(Category)
        .filter(
            Category.business_id == business_id,
            Category.slug == slug
        )
        .first()
    )

    if existing_category:
        raise ValueError("A category with this slug already exists")

    # Validate parent category, if provided
    parent = None

    if category_data.parent_id:
        parent = (
            db.query(Category)
            .filter(
                Category.id == category_data.parent_id,
                Category.business_id == business_id,
                Category.status == "active"
            )
            .first()
        )

        if parent is None:
            raise ValueError("Invalid parent category")

    category = Category(
        business_id=business_id,
        name=name,
        slug=slug,
        description=category_data.description,
        parent_id=parent.id if parent else None,
        status="active"
    )

    try:
        db.add(category)
        db.commit()
        db.refresh(category)

    except IntegrityError:
        db.rollback()
        raise ValueError("Category could not be created. Check the category slug.")

    except Exception:
        db.rollback()
        raise

    return category


def get_business_categories(
    db: Session,
    business_id
) -> list[Category]:

    categories = (
        db.query(Category)
        .filter(
            Category.business_id == business_id,
            Category.status == "active"
        )
        .order_by(Category.name)
        .all()
    )

    category_map = {
        category.id: category
        for category in categories
    }

    root_categories = []

    for category in categories:
        category.children = []

    for category in categories:
        if category.parent_id:
            parent = category_map.get(category.parent_id)

            if parent:
                parent.children.append(category)
        else:
            root_categories.append(category)

    return root_categories

from app.schemas.category import CategoryUpdate


def update_category(
    db: Session,
    business_id,
    category_id,
    category_data: CategoryUpdate
) -> Category:

    category = (
        db.query(Category)
        .filter(
            Category.id == category_id,
            Category.business_id == business_id
        )
        .first()
    )

    if category is None:
        raise ValueError("Category not found")

    update_data = category_data.model_dump(exclude_unset=True)

    if "name" in update_data:
        if not update_data["name"] or not update_data["name"].strip():
            raise ValueError("Category name cannot be empty")
        update_data["name"] = update_data["name"].strip()

    if "slug" in update_data:
        if not update_data["slug"] or not update_data["slug"].strip():
            raise ValueError("Category slug cannot be empty")
        update_data["slug"] = update_data["slug"].strip().lower()

        existing = (
            db.query(Category)
            .filter(
                Category.business_id == business_id,
                Category.slug == update_data["slug"],
                Category.id != category_id
            )
            .first()
        )

        if existing:
            raise ValueError("Category slug already exists")

    if "parent_id" in update_data and update_data["parent_id"] is not None:

        if update_data["parent_id"] == category_id:
            raise ValueError("A category cannot be its own parent")

        parent = (
            db.query(Category)
            .filter(
                Category.id == update_data["parent_id"],
                Category.business_id == business_id,
                Category.status == "active"
            )
            .first()
        )

        if parent is None:
            raise ValueError("Invalid parent category")

    for key, value in update_data.items():
        setattr(category, key, value)

    try:
        db.commit()
        db.refresh(category)
    except IntegrityError:
        db.rollback()
        raise ValueError("Unable to update category")
    except Exception:
        db.rollback()
        raise

    return category

def deactivate_category(
    db: Session,
    business_id,
    category_id
) -> Category:

    category = (
        db.query(Category)
        .filter(
            Category.id == category_id,
            Category.business_id == business_id
        )
        .first()
    )

    if category is None:
        raise ValueError("Category not found")

    if category.status == "inactive":
        raise ValueError("Category is already inactive")

    category.status = "inactive"

    db.commit()
    db.refresh(category)

    return category


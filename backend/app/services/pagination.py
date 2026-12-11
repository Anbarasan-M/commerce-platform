from math import ceil

from sqlalchemy import func, select
from sqlalchemy.orm import Session


def build_paginated_response(
    items: list,
    total: int,
    page: int,
    page_size: int,
) -> dict:
    """Build the standard paginated response payload."""
    total_pages = ceil(total / page_size) if total else 0
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def apply_sorting(stmt, model, sort_columns: dict, sort_by: str, sort_order: str):
    """Apply validated column sorting with a deterministic ID tie-breaker."""
    sort_column = sort_columns.get(sort_by)
    if sort_column is None:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")

    if sort_order not in {"asc", "desc"}:
        raise ValueError(f"Unsupported sort_order: {sort_order}")

    primary = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    tie_breaker = model.id.asc() if sort_order == "asc" else model.id.desc()
    return stmt.order_by(primary, tie_breaker)


def paginate_select(
    db: Session,
    stmt,
    *,
    page: int,
    page_size: int,
) -> tuple[list, int]:
    """Execute a SQLAlchemy 2.0 select() with total count and page slicing."""
    total = db.execute(
        select(func.count()).select_from(stmt.order_by(None).subquery())
    ).scalar_one()

    skip = (page - 1) * page_size
    if total == 0 or skip >= total:
        return [], total

    items = db.execute(stmt.offset(skip).limit(page_size)).scalars().all()
    return items, total

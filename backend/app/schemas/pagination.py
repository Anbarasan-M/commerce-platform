from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    """Standard paginated response envelope matching the Products API."""

    items: list[T]
    total: int
    page: int
    page_size: int
    total_pages: int

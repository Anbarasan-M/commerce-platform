from collections import deque
import threading
import time

from fastapi import HTTPException, Request, status

from app.core.config import settings


class InMemoryRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by client IP and route."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str, *, max_requests: int, window_seconds: int) -> int | None:
        """Record a request and return retry-after seconds if limited, else None."""
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                return retry_after

            bucket.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


auth_rate_limiter = InMemoryRateLimiter()


def _extract_client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit_auth(request: Request) -> None:
    """FastAPI dependency enforcing rate limits on authentication endpoints."""
    if not settings.RATE_LIMIT_ENABLED:
        return

    client_ip = _extract_client_ip(request)
    key = f"auth:{request.url.path}:{client_ip}"
    retry_after = auth_rate_limiter.check(
        key,
        max_requests=settings.AUTH_RATE_LIMIT_REQUESTS,
        window_seconds=settings.AUTH_RATE_LIMIT_WINDOW_SECONDS,
    )
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def rate_limit_guest_lookup(request: Request) -> None:
    """FastAPI dependency enforcing rate limits on guest order and return lookup/actions."""
    if not settings.RATE_LIMIT_ENABLED:
        return

    client_ip = _extract_client_ip(request)
    route = request.scope.get("route")
    route_path = getattr(route, "path", None) or request.url.path
    key = f"guest_lookup:{route_path}:{client_ip}"
    retry_after = auth_rate_limiter.check(
        key,
        max_requests=settings.AUTH_RATE_LIMIT_REQUESTS,
        window_seconds=settings.AUTH_RATE_LIMIT_WINDOW_SECONDS,
    )
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many guest order lookup attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def reset_rate_limiters() -> None:
    """Clear all in-memory rate-limit buckets (used in tests)."""
    auth_rate_limiter.reset()

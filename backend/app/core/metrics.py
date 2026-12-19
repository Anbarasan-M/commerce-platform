from collections import defaultdict
import threading
from typing import Iterable

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

DEFAULT_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _escape_label_value(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(label_names: tuple[str, ...], label_values: tuple[str, ...]) -> str:
    if not label_names:
        return ""
    pairs = [
        f'{name}="{_escape_label_value(str(value))}"'
        for name, value in zip(label_names, label_values)
    ]
    return "{" + ",".join(pairs) + "}"


class Counter:
    """Thread-safe Prometheus counter metric."""

    def __init__(self, name: str, documentation: str, label_names: tuple[str, ...] = ()) -> None:
        self.name = name
        self.documentation = documentation
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = defaultdict(float)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            self._values[key] += amount

    def get(self, **labels: str) -> float:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            return self._values.get(key, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.documentation}",
            f"# TYPE {self.name} counter",
        ]
        with self._lock:
            items = sorted(self._values.items())
        for label_vals, val in items:
            lbl = _format_labels(self.label_names, label_vals)
            lines.append(f"{self.name}{lbl} {val}")
        return lines


class Gauge:
    """Thread-safe Prometheus gauge metric."""

    def __init__(self, name: str, documentation: str, label_names: tuple[str, ...] = ()) -> None:
        self.name = name
        self.documentation = documentation
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            self._values[key] = float(value)

    def get(self, **labels: str) -> float:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            return self._values.get(key, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.documentation}",
            f"# TYPE {self.name} gauge",
        ]
        with self._lock:
            items = sorted(self._values.items())
        for label_vals, val in items:
            lbl = _format_labels(self.label_names, label_vals)
            lines.append(f"{self.name}{lbl} {val}")
        return lines


class Histogram:
    """Thread-safe Prometheus histogram metric."""

    def __init__(
        self,
        name: str,
        documentation: str,
        label_names: tuple[str, ...] = (),
        buckets: Iterable[float] = DEFAULT_LATENCY_BUCKETS,
    ) -> None:
        self.name = name
        self.documentation = documentation
        self.label_names = label_names
        self.buckets = tuple(sorted(buckets))
        self._lock = threading.Lock()
        self._bucket_counts: dict[tuple[str, ...], list[int]] = {}
        self._sums: dict[tuple[str, ...], float] = defaultdict(float)
        self._counts: dict[tuple[str, ...], int] = defaultdict(int)

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            counts = self._bucket_counts.get(key)
            if counts is None:
                counts = [0] * len(self.buckets)
                self._bucket_counts[key] = counts
            for idx, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[idx] += 1
            self._sums[key] += float(value)
            self._counts[key] += 1

    def get_count(self, **labels: str) -> int:
        key = tuple(str(labels.get(n, "")) for n in self.label_names)
        with self._lock:
            return self._counts.get(key, 0)

    def reset(self) -> None:
        with self._lock:
            self._bucket_counts.clear()
            self._sums.clear()
            self._counts.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.documentation}",
            f"# TYPE {self.name} histogram",
        ]
        with self._lock:
            keys = sorted(self._counts.keys())
            snapshot = [
                (key, list(self._bucket_counts[key]), self._sums[key], self._counts[key])
                for key in keys
            ]
        for label_vals, counts, total_sum, total_count in snapshot:
            for bound, cnt in zip(self.buckets, counts):
                lbl = _format_labels(
                    self.label_names + ("le",),
                    label_vals + (str(bound),),
                )
                lines.append(f"{self.name}_bucket{lbl} {cnt}")
            inf_lbl = _format_labels(
                self.label_names + ("le",),
                label_vals + ("+Inf",),
            )
            lines.append(f"{self.name}_bucket{inf_lbl} {total_count}")
            base_lbl = _format_labels(self.label_names, label_vals)
            lines.append(f"{self.name}_sum{base_lbl} {total_sum}")
            lines.append(f"{self.name}_count{base_lbl} {total_count}")
        return lines


# ---------------------------------------------------------------------------
# Application Metrics (Bounded Labels Only — No User/Order/Payment/Request IDs)
# ---------------------------------------------------------------------------

http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests processed",
    label_names=("method", "path", "status_code"),
)
http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    label_names=("method", "path"),
)
http_errors_total = Counter(
    "http_errors_total",
    "Total HTTP 4xx and 5xx responses",
    label_names=("method", "path", "status_class"),
)

db_pool_size_gauge = Gauge(
    "db_pool_size",
    "Configured SQLAlchemy connection pool size",
)
db_pool_checked_out_gauge = Gauge(
    "db_pool_checked_out",
    "Currently checked-out database connections",
)
db_pool_checked_in_gauge = Gauge(
    "db_pool_checked_in",
    "Idle database connections available in pool",
)
db_pool_overflow_gauge = Gauge(
    "db_pool_overflow",
    "Current SQLAlchemy connection pool overflow count",
)
db_checkout_timeouts_total = Counter(
    "db_checkout_timeouts_total",
    "Total database connection checkout or operational timeouts",
)

webhook_batch_duration_seconds = Histogram(
    "webhook_batch_duration_seconds",
    "Duration of webhook worker processing batches in seconds",
)
reconciliation_cycle_duration_seconds = Histogram(
    "reconciliation_cycle_duration_seconds",
    "Duration of reconciliation worker cycles in seconds",
)
worker_execution_failures_total = Counter(
    "worker_execution_failures_total",
    "Total background worker execution failures",
    label_names=("job_name",),
)

orders_created_total = Counter(
    "orders_created_total",
    "Total orders created via checkout",
)
checkout_failures_total = Counter(
    "checkout_failures_total",
    "Total failed checkout attempts",
)
payments_captured_total = Counter(
    "payments_captured_total",
    "Total payments captured",
)
refunds_processed_total = Counter(
    "refunds_processed_total",
    "Total refunds processed",
)
admin_conflict_audit_failures_total = Counter(
    "admin_conflict_audit_failures_total",
    "Total admin capture conflict audit persistence failures",
    label_names=("action",),
)

_ALL_METRICS = (
    http_requests_total,
    http_request_duration_seconds,
    http_errors_total,
    db_pool_size_gauge,
    db_pool_checked_out_gauge,
    db_pool_checked_in_gauge,
    db_pool_overflow_gauge,
    db_checkout_timeouts_total,
    webhook_batch_duration_seconds,
    reconciliation_cycle_duration_seconds,
    worker_execution_failures_total,
    orders_created_total,
    checkout_failures_total,
    payments_captured_total,
    refunds_processed_total,
    admin_conflict_audit_failures_total,
)


def reset_metrics() -> None:
    """Reset all in-memory metrics (used in tests)."""
    for metric in _ALL_METRICS:
        metric.reset()


def sample_db_pool_metrics(engine: Engine) -> dict[str, int]:
    """Read SQLAlchemy connection pool gauges without running a DB query."""
    pool = engine.pool
    size = int(pool.size()) if hasattr(pool, "size") else 0
    checked_out = int(pool.checkedout()) if hasattr(pool, "checkedout") else 0
    checked_in = int(pool.checkedin()) if hasattr(pool, "checkedin") else 0
    overflow = max(0, int(pool.overflow())) if hasattr(pool, "overflow") else 0

    db_pool_size_gauge.set(size)
    db_pool_checked_out_gauge.set(checked_out)
    db_pool_checked_in_gauge.set(checked_in)
    db_pool_overflow_gauge.set(overflow)
    return {
        "pool_size": size,
        "checked_out": checked_out,
        "checked_in": checked_in,
        "overflow": overflow,
    }


def render_prometheus_metrics(db: Session, *, engine: Engine) -> str:
    """Render all application, DB pool, and cross-worker Prometheus metrics."""
    from app.services.job_monitoring_service import (
        get_reconciliation_monitoring_stats,
        get_webhook_monitoring_stats,
        get_worker_execution_status,
    )

    sample_db_pool_metrics(engine)

    # Cross-process gauges sourced from existing monitoring service queries
    wh_stats = get_webhook_monitoring_stats(db)
    recon_stats = get_reconciliation_monitoring_stats(db)
    worker_status = get_worker_execution_status(db)["workers"]

    wh_events_gauge = Gauge(
        "webhook_events_total",
        "Webhook events by queue status",
        label_names=("status",),
    )
    for key, label in (
        ("processed_events", "processed"),
        ("ignored_events", "ignored"),
        ("failed_events", "failed"),
        ("pending_events", "pending"),
        ("currently_processing", "processing"),
    ):
        wh_events_gauge.set(wh_stats[key], status=label)

    wh_retries_gauge = Gauge(
        "webhook_events_waiting_retry",
        "Failed webhook events waiting for retry",
    )
    wh_retries_gauge.set(wh_stats["waiting_for_retry"])

    wh_exhausted_gauge = Gauge(
        "webhook_events_exhausted_retries",
        "Failed webhook events that exhausted max attempts",
    )
    wh_exhausted_gauge.set(wh_stats["exhausted_retries"])

    wh_expired_gauge = Gauge(
        "webhook_events_expired_leases",
        "Processing webhook events with expired leases",
    )
    wh_expired_gauge.set(wh_stats["expired_leases"])

    recon_gauge = Gauge(
        "reconciliation_records_total",
        "Reconciliation attempts and outcomes",
        label_names=("metric",),
    )
    for key in (
        "payment_attempts",
        "refund_attempts",
        "successful_reconciliations",
        "unchanged_records",
        "mismatches",
        "failed_reconciliations",
    ):
        recon_gauge.set(recon_stats[key], metric=key)

    worker_failures_gauge = Gauge(
        "worker_consecutive_failures",
        "Consecutive failures per background worker",
        label_names=("job_name",),
    )
    for job_name, info in worker_status.items():
        worker_failures_gauge.set(info["consecutive_failures"], job_name=job_name)

    audit_outbox_pending_gauge = Gauge(
        "admin_audit_outbox_pending",
        "Pending undelivered admin conflict audit outbox entries",
    )
    audit_outbox_pending_gauge.set(recon_stats["pending_admin_audits"])

    audit_outbox_failed_gauge = Gauge(
        "admin_audit_outbox_failed_deliveries",
        "Pending admin conflict audit outbox entries with prior failed delivery attempts",
    )
    audit_outbox_failed_gauge.set(recon_stats["failed_admin_audit_deliveries"])

    lines: list[str] = []
    for metric in (
        *_ALL_METRICS,
        wh_events_gauge,
        wh_retries_gauge,
        wh_exhausted_gauge,
        wh_expired_gauge,
        recon_gauge,
        worker_failures_gauge,
        audit_outbox_pending_gauge,
        audit_outbox_failed_gauge,
    ):
        lines.extend(metric.render())
    return "\n".join(lines) + "\n"

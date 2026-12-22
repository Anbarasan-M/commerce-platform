from __future__ import annotations

import argparse
from datetime import datetime
import logging
import signal
import threading
import time
from typing import Callable, Sequence
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import configure_logging, correlation_scope
from app.core.metrics import Histogram, worker_execution_failures_total
from app.database.database import SessionLocal
from app.services.inventory_reservation_service import expire_stale_reservations
from app.services.job_monitoring_service import finish_job_run, start_job_run

logger = logging.getLogger(__name__)

RESERVATION_EXPIRY_JOB_NAME = "reservation_expiry_worker"
RESERVATION_EXPIRY_ADVISORY_LOCK_ID = 748291034512345679
_LOCAL_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[int, threading.Lock] = {}

reservation_expiry_cycle_duration_seconds = Histogram(
    "reservation_expiry_cycle_duration_seconds",
    "Duration of inventory reservation expiry worker cycles",
)


def _get_local_lock(lock_id: int) -> threading.Lock:
    with _LOCAL_LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(lock_id)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[lock_id] = lock
        return lock


def _dialect_name(db: Session) -> str:
    if not hasattr(db, "get_bind"):
        return "local"
    bind = db.get_bind()
    return bind.dialect.name if bind is not None else "local"


def run_reservation_expiry_cycle(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    batch_size: int | None = None,
    now: datetime | None = None,
    lock_id: int = RESERVATION_EXPIRY_ADVISORY_LOCK_ID,
    stop_event: threading.Event | None = None,
) -> dict:
    """
    Execute one idempotent inventory reservation expiry cycle in an isolated DB session.

    Uses a dedicated non-committed PostgreSQL advisory lock connection (with local lock
    fallback for non-PG dialects) so multiple worker containers never process the same
    expiry batch concurrently while preserving expire_stale_reservations' canonical lock order.
    """
    if stop_event is not None and stop_event.is_set():
        return {"skipped": True, "reason": "shutdown_requested"}

    effective_batch_size = (
        batch_size if batch_size is not None else settings.RESERVATION_EXPIRY_BATCH_SIZE
    )
    if effective_batch_size <= 0:
        raise ValueError("batch_size must be positive")

    db = session_factory()
    lock_conn = None
    local_lock = None
    acquired = False
    cycle_id = f"resexp-{uuid.uuid4().hex[:12]}"
    run_id = None
    run_started_at = None

    with correlation_scope(cycle_id):
        try:
            if isinstance(db, Session) and _dialect_name(db) == "postgresql":
                lock_conn = db.get_bind().connect()
                acquired = bool(
                    lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(:lock_id)"),
                        {"lock_id": lock_id},
                    ).scalar_one()
                )
                if not acquired:
                    lock_conn.rollback()
                    lock_conn.close()
                    lock_conn = None
            else:
                local_lock = _get_local_lock(lock_id)
                acquired = local_lock.acquire(blocking=False)

            if not acquired:
                logger.info(
                    "Skipping reservation expiry cycle; advisory lock %s held by another worker",
                    lock_id,
                )
                return {"skipped": True, "reason": "lock_not_acquired"}

            run_id, run_started_at = start_job_run(
                db,
                job_name=RESERVATION_EXPIRY_JOB_NAME,
                worker_id=cycle_id,
                correlation_id=cycle_id,
            )

            started = time.perf_counter()
            summary = expire_stale_reservations(
                db,
                now=now,
                limit=effective_batch_size,
            )
            reservation_expiry_cycle_duration_seconds.observe(
                time.perf_counter() - started
            )
            logger.info(
                "Reservation expiry cycle completed",
                extra={
                    "checked_orders": summary["checked_orders"],
                    "expired_orders": summary["expired_orders"],
                    "released_reservations": summary["released_reservations"],
                },
            )
            finish_job_run(
                db,
                run_id,
                status="succeeded",
                started_at=run_started_at,
                summary=summary,
            )
            return summary
        except Exception as exc:
            worker_execution_failures_total.inc(job_name=RESERVATION_EXPIRY_JOB_NAME)
            if hasattr(db, "rollback"):
                db.rollback()
            if run_started_at is not None:
                finish_job_run(
                    db,
                    run_id,
                    status="failed",
                    started_at=run_started_at,
                    error_message=f"{type(exc).__name__}: {exc}",
                )
            raise
        finally:
            if acquired:
                try:
                    if lock_conn is not None:
                        lock_conn.execute(
                            text("SELECT pg_advisory_unlock(:lock_id)"),
                            {"lock_id": lock_id},
                        )
                    elif local_lock is not None and local_lock.locked():
                        local_lock.release()
                except Exception:
                    logger.exception(
                        "Failed to release reservation expiry advisory lock %s",
                        lock_id,
                    )
            if lock_conn is not None:
                try:
                    lock_conn.rollback()
                except Exception:
                    pass
                try:
                    lock_conn.close()
                except Exception:
                    pass
            db.close()


def run_reservation_expiry_worker_loop(
    *,
    stop_event: threading.Event,
    interval_seconds: float | None = None,
    batch_size: int | None = None,
    run_immediately: bool = True,
    session_factory: Callable[[], Session] = SessionLocal,
    job_fn: Callable[[], dict] | None = None,
) -> None:
    """Continuously run reservation expiry cycles until stop_event is set."""
    effective_interval = (
        interval_seconds
        if interval_seconds is not None
        else settings.RESERVATION_EXPIRY_INTERVAL_SECONDS
    )
    if effective_interval <= 0:
        raise ValueError("interval_seconds must be positive")

    execute = job_fn or (
        lambda: run_reservation_expiry_cycle(
            session_factory=session_factory,
            batch_size=batch_size,
            stop_event=stop_event,
        )
    )

    if run_immediately and not stop_event.is_set():
        try:
            execute()
        except Exception:
            logger.exception("Reservation expiry worker cycle failed")

    while not stop_event.is_set():
        if stop_event.wait(effective_interval):
            break
        try:
            execute()
        except Exception:
            logger.exception("Reservation expiry worker cycle failed")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dedicated background worker for expiring stale inventory reservations.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=settings.RESERVATION_EXPIRY_INTERVAL_SECONDS,
        help="Polling interval in seconds between expiry cycles.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=settings.RESERVATION_EXPIRY_BATCH_SIZE,
        help="Maximum number of candidate orders checked per cycle.",
    )
    parser.add_argument(
        "--no-run-immediately",
        action="store_true",
        help="Wait one full interval before running the first expiry cycle.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single reservation expiry cycle and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone reservation expiry worker."""
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    if args.batch_size <= 0:
        raise ValueError("batch_size must be positive")

    if args.once:
        run_reservation_expiry_cycle(batch_size=args.batch_size)
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        logger.info("Received signal %s; stopping reservation expiry worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Starting reservation expiry worker (interval=%ss, batch_size=%s)",
        args.interval_seconds,
        args.batch_size,
    )
    try:
        run_reservation_expiry_worker_loop(
            stop_event=stop_event,
            interval_seconds=args.interval_seconds,
            batch_size=args.batch_size,
            run_immediately=not args.no_run_immediately,
        )
    finally:
        logger.info("Reservation expiry worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

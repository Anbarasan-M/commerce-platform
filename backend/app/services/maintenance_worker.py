from __future__ import annotations

import argparse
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
from app.core.metrics import worker_execution_failures_total
from app.database.database import SessionLocal
from app.services.job_monitoring_service import (
    finish_job_run,
    prune_old_job_runs,
    recover_crashed_job_runs,
    start_job_run,
)

logger = logging.getLogger(__name__)

MAINTENANCE_JOB_NAME = "job_run_maintenance_worker"
MAINTENANCE_ADVISORY_LOCK_ID = 748291034512345680
_LOCAL_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[int, threading.Lock] = {}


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


def run_maintenance_cycle(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    retention_days: int | None = None,
    lock_id: int = MAINTENANCE_ADVISORY_LOCK_ID,
    stop_event: threading.Event | None = None,
) -> dict:
    """
    Recover stale 'running' WorkerJobRun rows and prune finished rows older than retention_days.

    Never deletes financial records, reconciliation logs, webhook events, or audit outbox rows.
    Protected by a PostgreSQL advisory lock so concurrent maintenance workers run safely.
    """
    if stop_event is not None and stop_event.is_set():
        return {"skipped": True, "reason": "shutdown_requested"}

    effective_retention_days = (
        retention_days if retention_days is not None else settings.JOB_RUN_RETENTION_DAYS
    )
    if effective_retention_days <= 0:
        raise ValueError("retention_days must be positive")

    db = session_factory()
    lock_conn = None
    local_lock = None
    acquired = False
    cycle_id = f"maint-{uuid.uuid4().hex[:12]}"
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
                    "Skipping maintenance cycle; advisory lock %s held by another worker",
                    lock_id,
                )
                return {"skipped": True, "reason": "lock_not_acquired"}

            run_id, run_started_at = start_job_run(
                db,
                job_name=MAINTENANCE_JOB_NAME,
                worker_id=cycle_id,
                correlation_id=cycle_id,
            )

            started = time.perf_counter()
            recovered_crashed = recover_crashed_job_runs(db)
            pruned_job_runs = prune_old_job_runs(
                db,
                retention_days=effective_retention_days,
            )
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            summary = {
                "recovered_crashed": recovered_crashed,
                "pruned_job_runs": pruned_job_runs,
                "retention_days": effective_retention_days,
                "duration_ms": duration_ms,
            }
            logger.info("Maintenance cycle completed", extra=summary)
            finish_job_run(
                db,
                run_id,
                status="succeeded",
                started_at=run_started_at,
                summary=summary,
            )
            return summary
        except Exception as exc:
            worker_execution_failures_total.inc(job_name=MAINTENANCE_JOB_NAME)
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
                        "Failed to release maintenance advisory lock %s",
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


def run_maintenance_worker_loop(
    *,
    stop_event: threading.Event,
    interval_seconds: float | None = None,
    retention_days: int | None = None,
    run_immediately: bool = True,
    session_factory: Callable[[], Session] = SessionLocal,
    job_fn: Callable[[], dict] | None = None,
) -> None:
    """Continuously run scheduled maintenance pruning cycles until stop_event is set."""
    effective_interval = (
        interval_seconds
        if interval_seconds is not None
        else settings.JOB_RUN_PRUNE_INTERVAL_SECONDS
    )
    if effective_interval <= 0:
        raise ValueError("interval_seconds must be positive")

    execute = job_fn or (
        lambda: run_maintenance_cycle(
            session_factory=session_factory,
            retention_days=retention_days,
            stop_event=stop_event,
        )
    )

    if run_immediately and not stop_event.is_set():
        try:
            execute()
        except Exception:
            logger.exception("Maintenance worker cycle failed")

    while not stop_event.is_set():
        if stop_event.wait(effective_interval):
            break
        try:
            execute()
        except Exception:
            logger.exception("Maintenance worker cycle failed")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scheduled maintenance worker for recovering crashed runs and pruning old WorkerJobRun rows.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=settings.JOB_RUN_PRUNE_INTERVAL_SECONDS,
        help="Polling interval in seconds between maintenance cycles.",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=settings.JOB_RUN_RETENTION_DAYS,
        help="Retention period in days for completed/failed WorkerJobRun rows.",
    )
    parser.add_argument(
        "--no-run-immediately",
        action="store_true",
        help="Wait one full interval before running the first maintenance cycle.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single maintenance cycle and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone maintenance worker."""
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    if args.retention_days <= 0:
        raise ValueError("retention_days must be positive")

    if args.once:
        run_maintenance_cycle(retention_days=args.retention_days)
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        logger.info("Received signal %s; stopping maintenance worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Starting maintenance worker (interval=%ss, retention_days=%s)",
        args.interval_seconds,
        args.retention_days,
    )
    try:
        run_maintenance_worker_loop(
            stop_event=stop_event,
            interval_seconds=args.interval_seconds,
            retention_days=args.retention_days,
            run_immediately=not args.no_run_immediately,
        )
    finally:
        logger.info("Maintenance worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

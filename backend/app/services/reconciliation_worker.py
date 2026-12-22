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
from app.core.metrics import (
    reconciliation_cycle_duration_seconds,
    worker_execution_failures_total,
)
from app.database.database import SessionLocal
from app.services.health_service import record_worker_heartbeat
from app.services.job_monitoring_service import finish_job_run, start_job_run
from app.services.reconciliation_runner import (
    DEFAULT_PAYMENT_BATCH_SIZE,
    DEFAULT_PAYMENT_STALE_MINUTES,
    DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
    DEFAULT_REFUND_BATCH_SIZE,
    DEFAULT_REFUND_STALE_MINUTES,
    run_reconciliation,
)

logger = logging.getLogger(__name__)

RECONCILIATION_ADVISORY_LOCK_ID = 748291034512345678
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


def try_acquire_reconciliation_lock(
    db: Session,
    *,
    lock_id: int = RECONCILIATION_ADVISORY_LOCK_ID,
) -> bool:
    """Acquire a non-blocking distributed lock (PostgreSQL advisory lock or local fallback)."""
    if _dialect_name(db) == "postgresql":
        acquired = db.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": lock_id},
        ).scalar_one()
        return bool(acquired)

    return _get_local_lock(lock_id).acquire(blocking=False)


def release_reconciliation_lock(
    db: Session,
    *,
    lock_id: int = RECONCILIATION_ADVISORY_LOCK_ID,
) -> None:
    """Release a previously acquired reconciliation lock."""
    if _dialect_name(db) == "postgresql":
        db.execute(
            text("SELECT pg_advisory_unlock(:lock_id)"),
            {"lock_id": lock_id},
        )
        return

    local_lock = _get_local_lock(lock_id)
    if local_lock.locked():
        local_lock.release()


def run_reconciliation_cycle(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    payment_stale_minutes: int = DEFAULT_PAYMENT_STALE_MINUTES,
    refund_stale_minutes: int = DEFAULT_REFUND_STALE_MINUTES,
    payment_batch_size: int = DEFAULT_PAYMENT_BATCH_SIZE,
    refund_batch_size: int = DEFAULT_REFUND_BATCH_SIZE,
    lock_id: int = RECONCILIATION_ADVISORY_LOCK_ID,
    stop_event: threading.Event | None = None,
) -> dict:
    """Execute one reconciliation cycle in an isolated database session."""
    if stop_event is not None and stop_event.is_set():
        return {"skipped": True, "reason": "shutdown_requested"}

    db = session_factory()
    lock_conn = None
    acquired = False
    cycle_id = f"recon-{uuid.uuid4().hex[:12]}"
    run_id = None
    run_started_at = None
    with correlation_scope(cycle_id):
        try:
            # Pin PostgreSQL advisory locks to a dedicated non-committed connection
            # so mid-cycle commits (job monitoring, per-item batch commits) never
            # return the locking backend connection back to the QueuePool early.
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
                acquired = try_acquire_reconciliation_lock(db, lock_id=lock_id)

            if not acquired:
                logger.info(
                    "Skipping reconciliation cycle; advisory lock %s is held by another worker",
                    lock_id,
                )
                return {"skipped": True, "reason": "lock_not_acquired"}

            run_id, run_started_at = start_job_run(
                db,
                job_name="reconciliation_worker",
                worker_id=cycle_id,
                correlation_id=cycle_id,
            )

            cycle_start = time.perf_counter()
            result = run_reconciliation(
                db,
                payment_stale_minutes=payment_stale_minutes,
                refund_stale_minutes=refund_stale_minutes,
                payment_batch_size=payment_batch_size,
                refund_batch_size=refund_batch_size,
                stop_event=stop_event,
            )
            audit_outbox_summary = None
            if isinstance(db, Session):
                from app.services.capture_conflict_service import (
                    process_pending_admin_audit_outbox,
                )

                audit_outbox_summary = process_pending_admin_audit_outbox(
                    db,
                    stop_event=stop_event,
                )

            reconciliation_cycle_duration_seconds.observe(
                time.perf_counter() - cycle_start
            )
            record_worker_heartbeat("reconciliation_worker", healthy=True)
            final_result = (
                {**result, "admin_audit_outbox": audit_outbox_summary}
                if audit_outbox_summary is not None
                and audit_outbox_summary.get("scanned", 0) > 0
                else result
            )
            finish_job_run(
                db,
                run_id,
                status="succeeded",
                started_at=run_started_at,
                summary=final_result,
            )
            return final_result
        except Exception as exc:
            worker_execution_failures_total.inc(job_name="reconciliation_worker")
            record_worker_heartbeat("reconciliation_worker", healthy=False)
            if hasattr(db, "rollback"):
                db.rollback()
            if run_started_at is not None:
                finish_job_run(
                    db,
                    run_id,
                    status="failed",
                    started_at=run_started_at,
                    error_message=str(exc),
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
                    else:
                        release_reconciliation_lock(db, lock_id=lock_id)
                except Exception:
                    logger.exception(
                        "Failed to release reconciliation advisory lock %s",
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


def run_reconciliation_worker_loop(
    *,
    stop_event: threading.Event,
    interval_seconds: float = DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
    run_immediately: bool = False,
    session_factory: Callable[[], Session] = SessionLocal,
    job_fn: Callable[[], dict] | None = None,
) -> None:
    """Continuously run reconciliation cycles until stop_event is set."""
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")

    execute = job_fn or (
        lambda: run_reconciliation_cycle(
            session_factory=session_factory,
            stop_event=stop_event,
        )
    )

    if run_immediately and not stop_event.is_set():
        try:
            execute()
        except Exception:
            logger.exception("Reconciliation worker cycle failed")

    while not stop_event.is_set():
        if stop_event.wait(interval_seconds):
            break
        try:
            execute()
        except Exception:
            logger.exception("Reconciliation worker cycle failed")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dedicated background worker for payment and refund reconciliation.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=settings.RECONCILIATION_INTERVAL_SECONDS,
        help="Polling interval in seconds between reconciliation cycles.",
    )
    parser.add_argument(
        "--run-immediately",
        action="store_true",
        default=settings.RECONCILIATION_RUN_IMMEDIATELY,
        help="Run one reconciliation cycle immediately on startup.",
    )
    parser.add_argument(
        "--no-run-immediately",
        action="store_true",
        help="Wait one full interval before running the first reconciliation cycle.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single reconciliation cycle and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone reconciliation worker process."""
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")

    if args.once:
        run_reconciliation_cycle()
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, frame):
        logger.info("Received signal %s; stopping reconciliation worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    run_immediately = bool(args.run_immediately) and not bool(args.no_run_immediately)
    logger.info(
        "Starting reconciliation worker (interval=%ss, run_immediately=%s)",
        args.interval_seconds,
        run_immediately,
    )
    try:
        run_reconciliation_worker_loop(
            stop_event=stop_event,
            interval_seconds=args.interval_seconds,
            run_immediately=run_immediately,
        )
    finally:
        logger.info("Reconciliation worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

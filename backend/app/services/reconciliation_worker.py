import argparse
import logging
import signal
import threading
from typing import Callable, Sequence

from sqlalchemy.orm import Session

from app.database.database import SessionLocal
from app.services.reconciliation_runner import (
    DEFAULT_PAYMENT_BATCH_SIZE,
    DEFAULT_PAYMENT_STALE_MINUTES,
    DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
    DEFAULT_REFUND_BATCH_SIZE,
    DEFAULT_REFUND_STALE_MINUTES,
    run_reconciliation,
)

logger = logging.getLogger(__name__)


def run_reconciliation_cycle(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    payment_stale_minutes: int = DEFAULT_PAYMENT_STALE_MINUTES,
    refund_stale_minutes: int = DEFAULT_REFUND_STALE_MINUTES,
    payment_batch_size: int = DEFAULT_PAYMENT_BATCH_SIZE,
    refund_batch_size: int = DEFAULT_REFUND_BATCH_SIZE,
) -> dict:
    """Execute one reconciliation cycle in an isolated database session."""
    db = session_factory()
    try:
        return run_reconciliation(
            db,
            payment_stale_minutes=payment_stale_minutes,
            refund_stale_minutes=refund_stale_minutes,
            payment_batch_size=payment_batch_size,
            refund_batch_size=refund_batch_size,
        )
    finally:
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

    execute = job_fn or (lambda: run_reconciliation_cycle(session_factory=session_factory))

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
        default=DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
        help="Polling interval in seconds between reconciliation cycles.",
    )
    parser.add_argument(
        "--run-immediately",
        action="store_true",
        help="Run one reconciliation cycle immediately on startup.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single reconciliation cycle and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone reconciliation worker process."""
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

    run_reconciliation_worker_loop(
        stop_event=stop_event,
        interval_seconds=args.interval_seconds,
        run_immediately=args.run_immediately,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Asynchronous lease-based transactional notification outbox worker (R6-1).

Follows the established R3/5C worker conventions from `settlement_audit_worker.py`:
  - Short claim transaction using PostgreSQL `FOR UPDATE SKIP LOCKED`.
  - External email provider send executes AFTER committing the claim (zero DB locks held).
  - Lease token ownership guard prevents stale workers from overwriting another claim.
  - Optional background lease renewal heartbeat for long-running batches.
  - Exponential backoff retry (`retry_scheduled`) and terminal `dead_lettered`.
  - Immediately wipes `encrypted_secret_payload = NULL` on `sent` and `dead_lettered`.
  - Authoritative DB-backed `WorkerJobRun` health recording.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import logging
import re
import signal
import threading
from typing import Any, Callable, Sequence
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import configure_logging, correlation_scope
from app.core.metrics import Counter, Histogram, worker_execution_failures_total
from app.core.notification_crypto import NotificationEncryptionError, decrypt_secret_payload
from app.database.database import SessionLocal
from app.models.notification_outbox import NotificationOutbox
from app.services.email_provider import (
    EmailMessage,
    EmailProvider,
    PermanentEmailError,
    TransientEmailError,
    get_email_provider,
)
from app.services.job_monitoring_service import (
    finish_job_run,
    record_worker_poll_heartbeat,
    start_job_run,
)
from app.services.notification_templates import UnknownTemplateError, render_notification_template

logger = logging.getLogger(__name__)

NOTIFICATION_JOB_NAME = "notification_worker"

_TEXT_SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(
        r"(?i)\b(secret|token|password|api_key|key_secret|signature|authorization)\s*[:=]\s*[^\s,;\"']+"
    ),
)

notifications_sent_total = Counter(
    "notification_outbox_sent_total",
    "Total notification outbox events delivered successfully",
    label_names=("channel",),
)

notifications_failed_total = Counter(
    "notification_outbox_failures_total",
    "Total notification outbox delivery failures by outcome stage",
    label_names=("stage",),
)

notification_batch_duration_seconds = Histogram(
    "notification_worker_batch_duration_seconds",
    "Duration of notification worker batch processing cycles",
)


def sanitize_notification_error(message: str | None, *, max_len: int = 500) -> str | None:
    """Redact potential token/secret fragments before persisting error text."""
    if not message:
        return None
    cleaned = str(message).strip()
    if not cleaned:
        return None
    for pattern in _TEXT_SECRET_PATTERNS:
        cleaned = pattern.sub(
            lambda m: (
                f"{m.group(1)}=[REDACTED]"
                if m.lastindex and m.group(1)
                else "Bearer [REDACTED]"
            ),
            cleaned,
        )
    return cleaned[:max_len]


def calculate_notification_retry_delay(
    attempt_number: int,
    *,
    base_backoff_seconds: int | None = None,
    max_backoff_seconds: int | None = None,
) -> int:
    """Compute bounded exponential backoff delay (seconds) for transient delivery failures."""
    base = max(1, int(base_backoff_seconds if base_backoff_seconds is not None else settings.NOTIFICATION_BASE_BACKOFF_SECONDS))
    cap = max(1, int(max_backoff_seconds if max_backoff_seconds is not None else settings.NOTIFICATION_MAX_BACKOFF_SECONDS))
    exponent = max(0, int(attempt_number) - 1)
    return min(cap, base * (2**exponent))


def recover_expired_notification_leases(db: Session) -> dict[str, int]:
    """Recover abandoned `processing` rows whose lease expired due to worker crash/restart."""
    now = datetime.now(timezone.utc)

    dead_res = db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.status == "processing",
            NotificationOutbox.locked_until.is_not(None),
            NotificationOutbox.locked_until < now,
            (NotificationOutbox.attempt_count + 1) >= NotificationOutbox.max_attempts,
        )
        .values(
            status="dead_lettered",
            attempt_count=NotificationOutbox.attempt_count + 1,
            dead_lettered_at=now,
            encrypted_secret_payload=None,
            locked_until=None,
            lease_token=None,
            next_retry_at=None,
            updated_at=now,
            last_error=func.coalesce(
                NotificationOutbox.last_error,
                "Worker lease expired at max attempts",
            ),
        )
    )

    requeue_res = db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.status == "processing",
            NotificationOutbox.locked_until.is_not(None),
            NotificationOutbox.locked_until < now,
            (NotificationOutbox.attempt_count + 1) < NotificationOutbox.max_attempts,
        )
        .values(
            status="retry_scheduled",
            attempt_count=NotificationOutbox.attempt_count + 1,
            locked_until=None,
            lease_token=None,
            next_retry_at=now,
            updated_at=now,
            last_error=func.coalesce(
                NotificationOutbox.last_error,
                "Worker lease expired prior to completion; requeued",
            ),
        )
    )

    requeued = int(requeue_res.rowcount or 0)
    dead_lettered = int(dead_res.rowcount or 0)
    if requeued > 0 or dead_lettered > 0:
        db.commit()
        logger.warning(
            "Recovered expired notification outbox leases",
            extra={"requeued": requeued, "dead_lettered": dead_lettered},
        )
    return {"requeued": requeued, "dead_lettered": dead_lettered}


def renew_notification_lease(
    db: Session,
    outbox_id: UUID,
    *,
    lease_token: str,
    lock_ttl_seconds: int,
) -> datetime | None:
    """Extend lease expiration only while this worker still owns lease_token."""
    now = datetime.now(timezone.utc)
    new_locked_until = now + timedelta(seconds=max(1, int(lock_ttl_seconds)))
    res = db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == outbox_id,
            NotificationOutbox.status == "processing",
            NotificationOutbox.lease_token == lease_token,
        )
        .values(locked_until=new_locked_until, updated_at=now)
    )
    if int(res.rowcount or 0) != 1:
        db.rollback()
        return None
    db.commit()
    return new_locked_until


def _start_lease_heartbeat(
    outbox_id: UUID,
    *,
    lease_token: str,
    lock_ttl_seconds: int,
    renew_interval_seconds: float,
    session_factory: Callable[[], Session],
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()

    def _run() -> None:
        while not stop_event.wait(renew_interval_seconds):
            hb_db = session_factory()
            try:
                if (
                    renew_notification_lease(
                        hb_db,
                        outbox_id,
                        lease_token=lease_token,
                        lock_ttl_seconds=lock_ttl_seconds,
                    )
                    is None
                ):
                    break
            except Exception:
                logger.exception(
                    "Notification lease heartbeat error",
                    extra={"outbox_id": str(outbox_id)},
                )
                hb_db.rollback()
            finally:
                hb_db.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return stop_event, thread


def _claim_due_notification_ids(
    db: Session,
    *,
    batch_size: int,
    lock_ttl_seconds: int,
    lease_token: str,
) -> list[UUID]:
    now = datetime.now(timezone.utc)
    due_ids = list(
        db.execute(
            select(NotificationOutbox.id)
            .where(
                NotificationOutbox.status.in_(("pending", "retry_scheduled")),
                NotificationOutbox.attempt_count < NotificationOutbox.max_attempts,
                or_(
                    NotificationOutbox.next_retry_at.is_(None),
                    NotificationOutbox.next_retry_at <= now,
                ),
                or_(
                    NotificationOutbox.locked_until.is_(None),
                    NotificationOutbox.locked_until < now,
                ),
            )
            .order_by(NotificationOutbox.created_at.asc(), NotificationOutbox.id.asc())
            .limit(max(1, int(batch_size)))
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    if not due_ids:
        db.commit()
        return []

    locked_until = now + timedelta(seconds=max(1, int(lock_ttl_seconds)))
    db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id.in_(due_ids),
            NotificationOutbox.status.in_(("pending", "retry_scheduled")),
        )
        .values(
            status="processing",
            locked_until=locked_until,
            lease_token=lease_token,
            updated_at=now,
        )
    )
    db.commit()

    claimed_set = set(
        db.execute(
            select(NotificationOutbox.id).where(
                NotificationOutbox.id.in_(due_ids),
                NotificationOutbox.status == "processing",
                NotificationOutbox.lease_token == lease_token,
            )
        )
        .scalars()
        .all()
    )
    return [oid for oid in due_ids if oid in claimed_set]


def _finalize_sent(
    db: Session,
    outbox_id: UUID,
    *,
    lease_token: str,
) -> bool:
    now = datetime.now(timezone.utc)
    res = db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == outbox_id,
            NotificationOutbox.status == "processing",
            NotificationOutbox.lease_token == lease_token,
        )
        .values(
            status="sent",
            sent_at=now,
            attempt_count=NotificationOutbox.attempt_count + 1,
            encrypted_secret_payload=None,  # Wipe sensitive material immediately on success.
            next_retry_at=None,
            locked_until=None,
            lease_token=None,
            last_error=None,
            updated_at=now,
        )
    )
    if int(res.rowcount or 0) != 1:
        db.rollback()
        return False
    db.commit()
    return True


def _finalize_failure(
    db: Session,
    outbox_id: UUID,
    *,
    lease_token: str,
    error_message: str,
    permanent: bool,
    base_backoff_seconds: int | None,
    max_backoff_seconds: int | None,
) -> str:
    """Record delivery failure conditionally under lease_token.

    Returns 'retry_scheduled', 'dead_lettered', or 'lease_lost'.
    """
    row = db.execute(
        select(
            NotificationOutbox.attempt_count,
            NotificationOutbox.max_attempts,
            NotificationOutbox.status,
            NotificationOutbox.lease_token,
        ).where(NotificationOutbox.id == outbox_id)
    ).first()
    if row is None or row.status != "processing" or row.lease_token != lease_token:
        db.rollback()
        return "lease_lost"

    next_attempts = int(row.attempt_count or 0) + 1
    max_attempts = int(row.max_attempts or 1)
    safe_err = sanitize_notification_error(error_message)
    now = datetime.now(timezone.utc)

    if permanent or next_attempts >= max_attempts:
        res = db.execute(
            update(NotificationOutbox)
            .where(
                NotificationOutbox.id == outbox_id,
                NotificationOutbox.status == "processing",
                NotificationOutbox.lease_token == lease_token,
            )
            .values(
                status="dead_lettered",
                attempt_count=next_attempts,
                dead_lettered_at=now,
                encrypted_secret_payload=None,  # Wipe sensitive material on terminal dead-letter.
                next_retry_at=None,
                locked_until=None,
                lease_token=None,
                last_error=safe_err,
                updated_at=now,
            )
        )
        if int(res.rowcount or 0) != 1:
            db.rollback()
            return "lease_lost"
        db.commit()
        return "dead_lettered"

    delay_s = calculate_notification_retry_delay(
        next_attempts,
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
    )
    res = db.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == outbox_id,
            NotificationOutbox.status == "processing",
            NotificationOutbox.lease_token == lease_token,
        )
        .values(
            status="retry_scheduled",
            attempt_count=next_attempts,
            next_retry_at=now + timedelta(seconds=delay_s),
            locked_until=None,
            lease_token=None,
            last_error=safe_err,
            updated_at=now,
        )
    )
    if int(res.rowcount or 0) != 1:
        db.rollback()
        return "lease_lost"
    db.commit()
    return "retry_scheduled"


def process_pending_notifications(
    db: Session,
    *,
    batch_size: int | None = None,
    lock_ttl_seconds: int | None = None,
    base_backoff_seconds: int | None = None,
    max_backoff_seconds: int | None = None,
    lease_renew_interval_seconds: float | None = 30.0,
    session_factory: Callable[[], Session] | None = None,
    provider: EmailProvider | None = None,
    encryption_key: str | None = None,
    worker_id: str | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Claim due NotificationOutbox rows, release DB locks before sending, and finalize under lease."""
    batch_start = datetime.now(timezone.utc)
    eff_batch = int(batch_size if batch_size is not None else settings.NOTIFICATION_WORKER_BATCH_SIZE)
    eff_ttl = int(lock_ttl_seconds if lock_ttl_seconds is not None else settings.NOTIFICATION_LOCK_TTL_SECONDS)
    lease_token = uuid4().hex
    resolved_worker_id = worker_id or f"notification-{lease_token[:8]}"

    counts: dict[str, int] = {
        "recovered_requeued": 0,
        "recovered_dead_lettered": 0,
        "claimed": 0,
        "sent": 0,
        "retry_scheduled": 0,
        "dead_lettered": 0,
        "lease_lost": 0,
    }

    run_id, run_started_at = start_job_run(
        db,
        job_name=NOTIFICATION_JOB_NAME,
        worker_id=resolved_worker_id,
    )

    recovered = recover_expired_notification_leases(db)
    counts["recovered_requeued"] = recovered["requeued"]
    counts["recovered_dead_lettered"] = recovered["dead_lettered"]

    due_ids = _claim_due_notification_ids(
        db,
        batch_size=eff_batch,
        lock_ttl_seconds=eff_ttl,
        lease_token=lease_token,
    )
    counts["claimed"] = len(due_ids)

    email_provider: EmailProvider | None = provider
    for idx, outbox_id in enumerate(due_ids):
        if should_stop is not None and should_stop():
            remaining = due_ids[idx:]
            if remaining:
                db.execute(
                    update(NotificationOutbox)
                    .where(
                        NotificationOutbox.id.in_(remaining),
                        NotificationOutbox.status == "processing",
                        NotificationOutbox.lease_token == lease_token,
                    )
                    .values(
                        status="pending",
                        locked_until=None,
                        lease_token=None,
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                db.commit()
            break

        # Scalar snapshot read; release DB transaction before calling external provider.
        snap = db.execute(
            select(
                NotificationOutbox.id,
                NotificationOutbox.idempotency_key,
                NotificationOutbox.event_type,
                NotificationOutbox.channel,
                NotificationOutbox.template_key,
                NotificationOutbox.recipient_address,
                NotificationOutbox.payload,
                NotificationOutbox.encrypted_secret_payload,
                NotificationOutbox.status,
                NotificationOutbox.lease_token,
            ).where(NotificationOutbox.id == outbox_id)
        ).first()
        db.commit()

        if snap is None or snap.status != "processing" or snap.lease_token != lease_token:
            counts["lease_lost"] += 1
            continue

        hb_stop = None
        hb_thread = None
        if lease_renew_interval_seconds and lease_renew_interval_seconds > 0:
            hb_factory = session_factory or (
                SessionLocal if db.get_bind().dialect.name == "postgresql" else None
            )
            if hb_factory is not None:
                hb_stop, hb_thread = _start_lease_heartbeat(
                    outbox_id,
                    lease_token=lease_token,
                    lock_ttl_seconds=eff_ttl,
                    renew_interval_seconds=lease_renew_interval_seconds,
                    session_factory=hb_factory,
                )

        try:
            with correlation_scope(f"notif-{str(outbox_id)[:8]}"):
                secret_data = (
                    decrypt_secret_payload(
                        snap.encrypted_secret_payload,
                        encryption_key=encryption_key,
                    )
                    if snap.encrypted_secret_payload
                    else {}
                )
                rendered = render_notification_template(
                    snap.template_key,
                    payload=snap.payload,
                    secret_payload=secret_data,
                )
                if email_provider is None:
                    email_provider = get_email_provider()
                email_provider.send(
                    EmailMessage(
                        to_address=snap.recipient_address,
                        subject=rendered.subject,
                        text_body=rendered.text_body,
                        html_body=rendered.html_body,
                        from_address=settings.EMAIL_FROM_ADDRESS,
                        from_name=settings.EMAIL_FROM_NAME,
                        event_type=snap.event_type,
                        idempotency_key=snap.idempotency_key,
                    )
                )
        except (PermanentEmailError, UnknownTemplateError, NotificationEncryptionError, ValueError) as exc:
            outcome = _finalize_failure(
                db,
                outbox_id,
                lease_token=lease_token,
                error_message=f"{type(exc).__name__}: {exc}",
                permanent=True,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            counts[outcome] += 1
            notifications_failed_total.inc(stage=outcome)
            logger.error(
                "Notification permanently failed",
                extra={
                    "outbox_id": str(outbox_id),
                    "event_type": snap.event_type,
                    "outcome": outcome,
                    "error_type": type(exc).__name__,
                },
            )
        except (TransientEmailError, Exception) as exc:
            outcome = _finalize_failure(
                db,
                outbox_id,
                lease_token=lease_token,
                error_message=f"{type(exc).__name__}: {exc}",
                permanent=False,
                base_backoff_seconds=base_backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            counts[outcome] += 1
            notifications_failed_total.inc(stage=outcome)
            logger.warning(
                "Notification delivery attempt failed",
                extra={
                    "outbox_id": str(outbox_id),
                    "event_type": snap.event_type,
                    "outcome": outcome,
                    "error_type": type(exc).__name__,
                },
            )
        else:
            if _finalize_sent(db, outbox_id, lease_token=lease_token):
                counts["sent"] += 1
                notifications_sent_total.inc(channel=snap.channel)
            else:
                counts["lease_lost"] += 1
                notifications_failed_total.inc(stage="lease_lost")
        finally:
            if hb_stop is not None:
                hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)

    duration_ms = round((datetime.now(timezone.utc) - batch_start).total_seconds() * 1000, 2)
    notification_batch_duration_seconds.observe(duration_ms / 1000.0)
    run_status = (
        "failed"
        if counts["dead_lettered"] > 0 and counts["sent"] == 0
        else "succeeded"
    )
    if run_status == "failed":
        worker_execution_failures_total.inc(job_name=NOTIFICATION_JOB_NAME)
    finish_job_run(
        db,
        run_id,
        status=run_status,
        started_at=run_started_at,
        summary=counts,
        error_message=(
            f"{counts['dead_lettered']} notification(s) dead-lettered"
            if counts["dead_lettered"] > 0
            else None
        ),
    )
    return counts


def run_notification_worker_loop(
    *,
    stop_event: threading.Event,
    poll_interval_seconds: float | None = None,
    batch_size: int | None = None,
    session_factory: Callable[[], Session] = SessionLocal,
    worker_id: str | None = None,
    provider: EmailProvider | None = None,
) -> None:
    """Continuously drain pending/retry_scheduled NotificationOutbox rows until stop_event is set."""
    eff_interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else settings.NOTIFICATION_WORKER_POLL_INTERVAL_SECONDS
    )
    eff_batch = (
        batch_size if batch_size is not None else settings.NOTIFICATION_WORKER_BATCH_SIZE
    )
    if eff_interval <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if eff_batch <= 0:
        raise ValueError("batch_size must be positive")

    resolved_worker_id = worker_id or f"notification-{uuid4().hex[:8]}"
    while not stop_event.is_set():
        db = session_factory()
        try:
            counts = process_pending_notifications(
                db,
                batch_size=eff_batch,
                session_factory=session_factory,
                provider=provider,
                worker_id=resolved_worker_id,
                should_stop=stop_event.is_set,
            )
            if counts.get("claimed", 0) == 0:
                record_worker_poll_heartbeat(
                    db,
                    job_name=NOTIFICATION_JOB_NAME,
                    worker_id=resolved_worker_id,
                    summary=counts,
                )
        except Exception:
            db.rollback()
            logger.exception("Unhandled error in notification worker loop")
        finally:
            db.close()

        if stop_event.wait(eff_interval):
            break


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dedicated background worker for draining NotificationOutbox events.",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=settings.NOTIFICATION_WORKER_POLL_INTERVAL_SECONDS,
        help="Polling interval in seconds between notification drain cycles.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=settings.NOTIFICATION_WORKER_BATCH_SIZE,
        help="Maximum number of notification events claimed per cycle.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process a single batch of due notifications and exit.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone notification outbox worker."""
    configure_logging()
    args = _build_arg_parser().parse_args(argv)
    if args.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if args.batch_size <= 0:
        raise ValueError("batch_size must be positive")

    if args.once:
        db = SessionLocal()
        try:
            process_pending_notifications(db, batch_size=args.batch_size)
        finally:
            db.close()
        return 0

    stop_event = threading.Event()

    def _handle_signal(signum, _frame) -> None:
        logger.info("Shutdown signal received (%s); stopping notification worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    run_notification_worker_loop(
        stop_event=stop_event,
        poll_interval_seconds=args.poll_interval_seconds,
        batch_size=args.batch_size,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

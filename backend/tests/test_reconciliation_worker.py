import threading

import pytest

from app.services.reconciliation_worker import (
    main,
    run_reconciliation_cycle,
    run_reconciliation_worker_loop,
)


def test_run_reconciliation_cycle_opens_and_closes_session(monkeypatch):
    closed = False
    passed_db = None

    class DummySession:
        def close(self):
            nonlocal closed
            closed = True

    dummy_db = DummySession()

    def fake_run_reconciliation(db, **kwargs):
        nonlocal passed_db
        passed_db = db
        return {"payments": {"checked": 0}, "refunds": {"checked": 0}}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        fake_run_reconciliation,
    )

    result = run_reconciliation_cycle(session_factory=lambda: dummy_db)

    assert passed_db is dummy_db
    assert closed is True
    assert result == {"payments": {"checked": 0}, "refunds": {"checked": 0}}


def test_run_reconciliation_worker_loop_runs_isolates_errors_and_stops():
    with pytest.raises(ValueError, match="interval_seconds"):
        run_reconciliation_worker_loop(
            stop_event=threading.Event(),
            interval_seconds=0,
        )

    stop_event = threading.Event()
    calls = 0

    def flaky_job():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient error")
        stop_event.set()
        return {"payments": {}, "refunds": {}}

    run_reconciliation_worker_loop(
        stop_event=stop_event,
        interval_seconds=0.01,
        run_immediately=True,
        job_fn=flaky_job,
    )

    assert calls == 2


def test_reconciliation_worker_cli_once_and_invalid_interval(monkeypatch):
    called = 0

    def fake_cycle():
        nonlocal called
        called += 1
        return {"payments": {}, "refunds": {}}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation_cycle",
        fake_cycle,
    )

    exit_code = main(["--once"])
    assert exit_code == 0
    assert called == 1

    with pytest.raises(ValueError, match="interval_seconds"):
        main(["--interval-seconds", "0"])

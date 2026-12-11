import threading

import pytest

from app.services.reconciliation_worker import (
    RECONCILIATION_ADVISORY_LOCK_ID,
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


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakePostgresSession:
    class _Bind:
        class _Dialect:
            name = "postgresql"

        dialect = _Dialect()

    def __init__(self, lock_acquired: bool):
        self.lock_acquired = lock_acquired
        self.executed_sql: list[tuple[str, dict]] = []
        self.rolled_back = False
        self.closed = False

    def get_bind(self):
        return self._Bind()

    def execute(self, statement, params=None):
        sql = str(statement)
        self.executed_sql.append((sql, params or {}))
        if "pg_try_advisory_lock" in sql:
            return _FakeScalarResult(self.lock_acquired)
        if "pg_advisory_unlock" in sql:
            return _FakeScalarResult(True)
        raise AssertionError(f"Unexpected SQL: {sql}")

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_reconciliation_cycle_postgresql_advisory_lock_acquired_and_released(monkeypatch):
    fake_db = _FakePostgresSession(lock_acquired=True)
    ran = False

    def fake_run_reconciliation(db, **kwargs):
        nonlocal ran
        ran = True
        return {"payments": {"checked": 1}, "refunds": {"checked": 0}}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        fake_run_reconciliation,
    )

    result = run_reconciliation_cycle(session_factory=lambda: fake_db)

    assert ran is True
    assert result == {"payments": {"checked": 1}, "refunds": {"checked": 0}}
    assert fake_db.closed is True
    assert fake_db.rolled_back is False
    assert len(fake_db.executed_sql) == 2
    assert "pg_try_advisory_lock" in fake_db.executed_sql[0][0]
    assert fake_db.executed_sql[0][1] == {"lock_id": RECONCILIATION_ADVISORY_LOCK_ID}
    assert "pg_advisory_unlock" in fake_db.executed_sql[1][0]
    assert fake_db.executed_sql[1][1] == {"lock_id": RECONCILIATION_ADVISORY_LOCK_ID}


def test_reconciliation_cycle_skips_when_postgresql_advisory_lock_held(monkeypatch):
    fake_db = _FakePostgresSession(lock_acquired=False)
    ran = False

    def fake_run_reconciliation(db, **kwargs):
        nonlocal ran
        ran = True
        return {}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        fake_run_reconciliation,
    )

    result = run_reconciliation_cycle(session_factory=lambda: fake_db)

    assert ran is False
    assert result == {"skipped": True, "reason": "lock_not_acquired"}
    assert fake_db.closed is True
    assert len(fake_db.executed_sql) == 1
    assert "pg_try_advisory_lock" in fake_db.executed_sql[0][0]


def test_reconciliation_cycle_releases_postgresql_lock_after_error(monkeypatch):
    fake_db = _FakePostgresSession(lock_acquired=True)

    def failing_run_reconciliation(db, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        failing_run_reconciliation,
    )

    with pytest.raises(RuntimeError, match="boom"):
        run_reconciliation_cycle(session_factory=lambda: fake_db)

    assert fake_db.rolled_back is True
    assert fake_db.closed is True
    assert len(fake_db.executed_sql) == 2
    assert "pg_advisory_unlock" in fake_db.executed_sql[1][0]


def test_reconciliation_cycle_prevents_concurrent_duplicate_execution(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    class DummySession:
        def rollback(self):
            pass

        def close(self):
            pass

    def slow_run_reconciliation(db, **kwargs):
        entered.set()
        release.wait(timeout=2.0)
        return {"payments": {"checked": 1}, "refunds": {"checked": 0}}

    monkeypatch.setattr(
        "app.services.reconciliation_worker.run_reconciliation",
        slow_run_reconciliation,
    )

    first_result = {}

    def run_first():
        first_result["value"] = run_reconciliation_cycle(
            session_factory=DummySession,
            lock_id=999001,
        )

    worker_thread = threading.Thread(target=run_first)
    worker_thread.start()
    assert entered.wait(timeout=2.0)

    second_result = run_reconciliation_cycle(
        session_factory=DummySession,
        lock_id=999001,
    )

    release.set()
    worker_thread.join(timeout=2.0)

    assert second_result == {"skipped": True, "reason": "lock_not_acquired"}
    assert first_result["value"] == {
        "payments": {"checked": 1},
        "refunds": {"checked": 0},
    }

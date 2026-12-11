import pytest

from app.core.config import settings
from app.database import database as db_module
from app.database import dependencies as dep_module


def test_build_engine_kwargs_configures_pool_for_postgresql():
    kwargs = db_module._build_engine_kwargs()
    assert kwargs["echo"] is False
    assert kwargs["pool_pre_ping"] is True
    if settings.DATABASE_URL.startswith("postgresql"):
        assert kwargs["pool_size"] == settings.DB_POOL_SIZE
        assert kwargs["max_overflow"] == settings.DB_MAX_OVERFLOW
        assert kwargs["pool_timeout"] == settings.DB_POOL_TIMEOUT
        assert kwargs["pool_recycle"] == settings.DB_POOL_RECYCLE


def test_get_db_rolls_back_on_error_and_always_closes(monkeypatch):
    events = []

    class DummySession:
        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    monkeypatch.setattr(dep_module, "SessionLocal", lambda: DummySession())

    # Normal path: closes without rollback
    gen = dep_module.get_db()
    sess = next(gen)
    assert isinstance(sess, DummySession)
    with pytest.raises(StopIteration):
        next(gen)
    assert events == ["close"]

    # Error path: rolls back then closes
    events.clear()
    gen_err = dep_module.get_db()
    next(gen_err)
    with pytest.raises(RuntimeError, match="boom"):
        gen_err.throw(RuntimeError("boom"))
    assert events == ["rollback", "close"]

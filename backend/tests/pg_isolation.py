"""
Disposable PostgreSQL test database isolation utilities.

Creates an ephemeral PostgreSQL database per pytest session (or connects to an explicitly
configured POSTGRES_TEST_DATABASE_URL), runs Alembic migrations (installing constraints
and triggers such as seller_ledger_entries immutability), and drops the ephemeral database
on teardown without ever writing to or deleting from the persistent development database.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_SAFE_IDENT_RE = re.compile(r"^[a-z0-9_]+$")


def _quote_ident(name: str) -> str:
    if not _SAFE_IDENT_RE.match(name):
        raise ValueError(f"Unsafe PostgreSQL identifier: {name}")
    return f'"{name}"'


@contextmanager
def ephemeral_pg_session_factory():
    """
    Yield (pg_engine, sessionmaker) bound to an isolated PostgreSQL test database.

    Uses POSTGRES_TEST_DATABASE_URL when explicitly supplied (provided it differs from the
    persistent development DATABASE_URL); otherwise creates a fresh temporary database,
    applies `alembic upgrade head`, and drops the temporary database on exit.
    """
    explicit_test_url = os.getenv("POSTGRES_TEST_DATABASE_URL")
    base_url_str = explicit_test_url or settings.DATABASE_URL
    if not base_url_str.startswith("postgresql"):
        pytest.skip("PostgreSQL URL not configured")

    base_url = make_url(base_url_str)
    persistent_url = make_url(settings.DATABASE_URL)

    # If user explicitly supplied a distinct pre-provisioned test database, use it directly.
    if explicit_test_url and base_url.database != persistent_url.database:
        pg_engine = create_engine(base_url_str, connect_args={"connect_timeout": 3})
        try:
            with pg_engine.connect():
                pass
        except OperationalError as exc:
            pg_engine.dispose()
            pytest.skip(f"PostgreSQL test database not reachable: {exc}")

        factory = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
        try:
            yield pg_engine, factory
        finally:
            pg_engine.dispose()
        return

    maintenance_url = base_url.set(database="postgres")
    ephemeral_db = f"commerce_platform_test_{uuid.uuid4().hex[:12]}"
    quoted_db = _quote_ident(ephemeral_db)

    admin_engine = create_engine(
        maintenance_url,
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f"CREATE DATABASE {quoted_db}"))
    except OperationalError as exc:
        admin_engine.dispose()
        pytest.skip(f"PostgreSQL server not reachable or cannot create test DB: {exc}")
    except Exception:
        admin_engine.dispose()
        raise

    ephemeral_url = base_url.set(database=ephemeral_db)
    ephemeral_url_str = ephemeral_url.render_as_string(hide_password=False)

    # Apply real Alembic schema + PostgreSQL triggers on the ephemeral database.
    orig_settings_url = settings.DATABASE_URL
    try:
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option("path_separator", "os")
        alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
        alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))
        settings.DATABASE_URL = ephemeral_url_str
        command.upgrade(alembic_cfg, "head")
    except Exception:
        settings.DATABASE_URL = orig_settings_url
        with admin_engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": ephemeral_db},
            )
            conn.execute(text(f"DROP DATABASE IF EXISTS {quoted_db}"))
        admin_engine.dispose()
        raise
    finally:
        settings.DATABASE_URL = orig_settings_url

    pg_engine = create_engine(ephemeral_url_str, connect_args={"connect_timeout": 3})
    assert pg_engine.url.database == ephemeral_db
    factory = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    try:
        yield pg_engine, factory
    finally:
        pg_engine.dispose()
        try:
            with admin_engine.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :db AND pid <> pg_backend_pid()"
                    ),
                    {"db": ephemeral_db},
                )
                conn.execute(text(f"DROP DATABASE IF EXISTS {quoted_db}"))
        finally:
            admin_engine.dispose()

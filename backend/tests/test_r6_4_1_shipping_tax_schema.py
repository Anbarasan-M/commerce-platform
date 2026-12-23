from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import text

from app.core.config import settings
from tests.pg_isolation import _BACKEND_DIR, ephemeral_pg_session_factory


def test_postgres_r6_4_1_migration_constraints_and_downgrade():
    with ephemeral_pg_session_factory() as (pg_engine, _):
        # Verify default columns and CHECK constraints on ShippingRule, TaxRule, Refund
        now = datetime.now(timezone.utc)
        with pg_engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO shipping_rules
                        (id, country_code, region, currency, flat_rate, free_shipping_threshold,
                         priority, is_active, effective_from, effective_until)
                    VALUES
                        (:id, 'IN', 'Karnataka', 'INR', 50.00, 999.00, 10, true, :ef, :eu)
                    """
                ),
                {"id": uuid.uuid4(), "ef": now, "eu": now + timedelta(days=30)},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO tax_rules
                        (id, country_code, region, tax_class, tax_name, rate, currency, priority, is_active)
                    VALUES
                        (:id, 'IN', NULL, 'standard', 'GST', 0.1800, 'INR', 5, true)
                    """
                ),
                {"id": uuid.uuid4()},
            )

        # Negative flat_rate rejected
        with pytest.raises(Exception):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO shipping_rules (id, currency, flat_rate)
                        VALUES (:id, 'INR', -1.00)
                        """
                    ),
                    {"id": uuid.uuid4()},
                )

        # Invalid tax rate > 1 rejected
        with pytest.raises(Exception):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO tax_rules (id, tax_class, tax_name, rate)
                        VALUES (:id, 'standard', 'Bad', 1.2500)
                        """
                    ),
                    {"id": uuid.uuid4()},
                )

        # Invalid effective date range rejected
        with pytest.raises(Exception):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO shipping_rules (id, currency, flat_rate, effective_from, effective_until)
                        VALUES (:id, 'INR', 10.00, :ef, :eu)
                        """
                    ),
                    {"id": uuid.uuid4(), "ef": now, "eu": now - timedelta(days=1)},
                )

        # Verify column defaults exist on products, orders, seller_orders, order_items, refunds
        with pg_engine.connect() as conn:
            for tbl, col in [
                ("products", "tax_class"),
                ("orders", "tax_amount"),
                ("orders", "tax_snapshot"),
                ("seller_orders", "tax_amount"),
                ("seller_orders", "tax_snapshot"),
                ("seller_orders", "shipping_rule_snapshot"),
                ("order_items", "tax_amount"),
                ("order_items", "tax_snapshot"),
                ("refunds", "tax_refund_amount"),
            ]:
                exists = conn.execute(
                    text(
                        """
                        SELECT count(*) FROM information_schema.columns
                        WHERE table_name = :tbl AND column_name = :col
                        """
                    ),
                    {"tbl": tbl, "col": col},
                ).scalar()
                assert exists == 1, f"Missing column {tbl}.{col}"

        # Downgrade -> u8d9e0f1a2b3 and re-upgrade -> v9e0f1a2b3c4
        orig_url = settings.DATABASE_URL
        try:
            settings.DATABASE_URL = pg_engine.url.render_as_string(hide_password=False)
            alembic_cfg = AlembicConfig()
            alembic_cfg.set_main_option("path_separator", "os")
            alembic_cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
            alembic_cfg.set_main_option("prepend_sys_path", str(_BACKEND_DIR))

            command.downgrade(alembic_cfg, "u8d9e0f1a2b3")
            command.upgrade(alembic_cfg, "head")
            with pg_engine.connect() as conn:
                assert conn.execute(text("SELECT count(*) FROM shipping_rules")).scalar() == 0
                assert conn.execute(text("SELECT count(*) FROM tax_rules")).scalar() == 0
        finally:
            settings.DATABASE_URL = orig_url

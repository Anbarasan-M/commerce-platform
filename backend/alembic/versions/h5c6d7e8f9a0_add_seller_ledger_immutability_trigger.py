"""add seller_ledger_entries immutability trigger

Revision ID: h5c6d7e8f9a0
Revises: g4b5c6d7e8f9
Create Date: 2026-12-18 12:55:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "h5c6d7e8f9a0"
down_revision: Union[str, Sequence[str], None] = "g4b5c6d7e8f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create PostgreSQL trigger rejecting UPDATE and DELETE on seller_ledger_entries."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_seller_ledger_entry_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'seller_ledger_entries is immutable and cannot be modified or deleted (operation: %)', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_seller_ledger_entries_immutable ON seller_ledger_entries;
        CREATE TRIGGER trg_seller_ledger_entries_immutable
        BEFORE UPDATE OR DELETE ON seller_ledger_entries
        FOR EACH ROW
        EXECUTE FUNCTION prevent_seller_ledger_entry_mutation();
        """
    )


def downgrade() -> None:
    """Remove PostgreSQL immutability trigger from seller_ledger_entries."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_seller_ledger_entries_immutable ON seller_ledger_entries;"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS prevent_seller_ledger_entry_mutation();"
    )

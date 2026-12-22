"""harden seller settlements and add settlement audit outbox

Revision ID: n1c2d3e4f5a6
Revises: m0b1c2d3e4f5
Create Date: 2026-12-22 08:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "n1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "m0b1c2d3e4f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_STATUS_METADATA_CHECK_SQL = (
    "is_legacy = true "
    "OR ("
    "(status = 'pending' AND approved_at IS NULL AND approved_by_user_id IS NULL "
    "AND paid_at IS NULL AND paid_by_user_id IS NULL AND payout_reference IS NULL "
    "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
    "OR (status = 'approved' AND approved_at IS NOT NULL "
    "AND paid_at IS NULL AND paid_by_user_id IS NULL AND payout_reference IS NULL "
    "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
    "OR (status = 'paid' AND approved_at IS NOT NULL AND paid_at IS NOT NULL "
    "AND payout_method IS NOT NULL AND length(trim(payout_method)) > 0 "
    "AND payout_reference IS NOT NULL AND length(trim(payout_reference)) > 0 "
    "AND failed_at IS NULL AND failed_by_user_id IS NULL AND failure_reason IS NULL) "
    "OR (status = 'failed' AND failed_at IS NOT NULL "
    "AND failure_reason IS NOT NULL AND length(trim(failure_reason)) > 0 "
    "AND paid_at IS NULL AND paid_by_user_id IS NULL)"
    ")"
)


def upgrade() -> None:
    """
    Harden seller_settlements / seller_settlement_items for safe admin payouts,
    install PostgreSQL immutability & integrity triggers, and add settlement_audit_outbox.
    """
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # ------------------------------------------------------------------
    # 1. Inspect existing seller_settlements data before constraint tightening
    # ------------------------------------------------------------------
    dup_refs = bind.execute(
        sa.text(
            """
            SELECT upper(trim(payout_reference)) AS norm_ref, COUNT(*) AS cnt
            FROM seller_settlements
            WHERE status = 'paid'
              AND payout_reference IS NOT NULL
              AND length(trim(payout_reference)) > 0
            GROUP BY upper(trim(payout_reference))
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()
    if dup_refs:
        raise RuntimeError(
            "Cannot create global confirmed payout_reference unique index: "
            f"duplicate confirmed payout_reference values exist ({[r[0] for r in dup_refs]})"
        )

    # ------------------------------------------------------------------
    # 2. Add missing fields to seller_settlements safely
    # ------------------------------------------------------------------
    ss_cols = {c["name"] for c in insp.get_columns("seller_settlements")}

    if "idempotency_key" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column("idempotency_key", sa.String(length=120), nullable=True),
        )
    if "created_by_user_id" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column("created_by_user_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_seller_settlements_created_by_user_id",
            "seller_settlements",
            "users",
            ["created_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if "failed_by_user_id" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column("failed_by_user_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_seller_settlements_failed_by_user_id",
            "seller_settlements",
            "users",
            ["failed_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )
    if "failed_at" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "failure_reason" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column("failure_reason", sa.Text(), nullable=True),
        )
    if "version" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column(
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            ),
        )
    if "is_legacy" not in ss_cols:
        op.add_column(
            "seller_settlements",
            sa.Column(
                "is_legacy",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
        )

    # Normalize existing historical currency codes and non-empty payout references without fabricating facts.
    bind.execute(
        sa.text(
            "UPDATE seller_settlements SET currency = upper(trim(currency)) "
            "WHERE currency <> upper(trim(currency))"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE seller_settlements "
            "SET payout_reference = upper(trim(payout_reference)) "
            "WHERE payout_reference IS NOT NULL "
            "AND length(trim(payout_reference)) > 0 "
            "AND payout_reference <> upper(trim(payout_reference))"
        )
    )
    # Mark historical records that do not satisfy strict Phase 5A metadata invariants as grandfathered legacy rows
    # instead of inventing timestamps, actors, or payout references.
    bind.execute(
        sa.text(
            f"""
            UPDATE seller_settlements
            SET is_legacy = true
            WHERE NOT ({_STATUS_METADATA_CHECK_SQL})
            """
        )
    )

    op.create_check_constraint(
        "ck_seller_settlement_version_positive",
        "seller_settlements",
        "version >= 1",
    )
    op.create_check_constraint(
        "ck_seller_settlement_currency_iso",
        "seller_settlements",
        "length(trim(currency)) = 3 AND currency = upper(currency)",
    )
    op.create_check_constraint(
        "ck_seller_settlement_status_metadata_consistent",
        "seller_settlements",
        _STATUS_METADATA_CHECK_SQL,
    )
    op.create_index(
        "uq_seller_settlements_business_idempotency_key",
        "seller_settlements",
        ["business_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_seller_settlements_confirmed_payout_reference",
        "seller_settlements",
        [sa.text("upper(trim(payout_reference))")],
        unique=True,
        postgresql_where=sa.text(
            "status = 'paid' AND payout_reference IS NOT NULL AND length(trim(payout_reference)) > 0"
        ),
    )

    # ------------------------------------------------------------------
    # 3. Update seller_settlement_items for safe failed-settlement release
    # ------------------------------------------------------------------
    insp.clear_cache()
    ssi_cols = {c["name"] for c in insp.get_columns("seller_settlement_items")}
    if "is_active" not in ssi_cols:
        op.add_column(
            "seller_settlement_items",
            sa.Column(
                "is_active",
                sa.Boolean(),
                server_default=sa.text("true"),
                nullable=False,
            ),
        )
    if "released_at" not in ssi_cols:
        op.add_column(
            "seller_settlement_items",
            sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        )

    # Safely release items belonging to any historical failed settlements while preserving item records.
    bind.execute(
        sa.text(
            """
            UPDATE seller_settlement_items AS ssi
            SET is_active = false,
                released_at = COALESCE(ssi.released_at, ss.failed_at, ss.updated_at, ss.created_at, now())
            FROM seller_settlements AS ss
            WHERE ssi.settlement_id = ss.id
              AND ss.status = 'failed'
              AND (ssi.is_active = true OR ssi.released_at IS NULL)
            """
        )
    )

    # Drop unconditional unique constraint(s) on ledger_entry_id discovered via inspection.
    for uq in insp.get_unique_constraints("seller_settlement_items"):
        if uq.get("column_names") == ["ledger_entry_id"] and uq.get("name"):
            op.drop_constraint(uq["name"], "seller_settlement_items", type_="unique")
    for idx in insp.get_indexes("seller_settlement_items"):
        if (
            idx.get("unique")
            and idx.get("column_names") == ["ledger_entry_id"]
            and idx.get("name")
            and idx.get("name") != "uq_seller_settlement_items_active_ledger_entry"
        ):
            op.drop_index(idx["name"], table_name="seller_settlement_items")

    # Replace ON DELETE CASCADE on settlement_id with RESTRICT so history cannot vanish silently.
    for fk in insp.get_foreign_keys("seller_settlement_items"):
        if (
            fk.get("constrained_columns") == ["settlement_id"]
            and fk.get("referred_table") == "seller_settlements"
            and fk.get("name")
        ):
            op.drop_constraint(
                fk["name"], "seller_settlement_items", type_="foreignkey"
            )
    op.create_foreign_key(
        "seller_settlement_items_settlement_id_fkey",
        "seller_settlement_items",
        "seller_settlements",
        ["settlement_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.create_check_constraint(
        "ck_seller_settlement_item_release_state",
        "seller_settlement_items",
        "(is_active = true AND released_at IS NULL) OR (is_active = false AND released_at IS NOT NULL)",
    )
    op.create_unique_constraint(
        "uq_seller_settlement_items_settlement_entry",
        "seller_settlement_items",
        ["settlement_id", "ledger_entry_id"],
    )
    op.create_index(
        "uq_seller_settlement_items_active_ledger_entry",
        "seller_settlement_items",
        ["ledger_entry_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index(
        "ix_seller_settlement_items_settlement_active",
        "seller_settlement_items",
        ["settlement_id", "is_active"],
        unique=False,
    )

    # ------------------------------------------------------------------
    # 4. PostgreSQL immutability, transition, and item-integrity triggers
    # ------------------------------------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_seller_settlement_lifecycle()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'seller_settlements records are historical and cannot be deleted (settlement id: %)', OLD.id;
            END IF;

            IF OLD.business_id IS DISTINCT FROM NEW.business_id
               OR OLD.settlement_number IS DISTINCT FROM NEW.settlement_number
               OR OLD.currency IS DISTINCT FROM NEW.currency
               OR OLD.created_at IS DISTINCT FROM NEW.created_at
               OR OLD.is_legacy IS DISTINCT FROM NEW.is_legacy THEN
                RAISE EXCEPTION 'seller_settlements identity fields cannot be modified (settlement id: %)', OLD.id;
            END IF;

            IF OLD.status = 'paid' THEN
                RAISE EXCEPTION 'Paid settlement % is immutable and cannot be modified', OLD.id;
            END IF;

            IF OLD.status = 'failed' THEN
                RAISE EXCEPTION 'Failed settlement % is terminal and cannot be reopened or modified', OLD.id;
            END IF;

            IF NOT (
                (OLD.status = 'pending' AND NEW.status IN ('pending', 'approved', 'failed'))
                OR (OLD.status = 'approved' AND NEW.status IN ('approved', 'paid', 'failed'))
            ) THEN
                RAISE EXCEPTION 'Invalid settlement status transition from % to % for settlement %',
                    OLD.status, NEW.status, OLD.id;
            END IF;

            IF OLD.status = 'approved' AND (
                OLD.gross_amount IS DISTINCT FROM NEW.gross_amount
                OR OLD.commission_amount IS DISTINCT FROM NEW.commission_amount
                OR OLD.refund_amount IS DISTINCT FROM NEW.refund_amount
                OR OLD.adjustment_amount IS DISTINCT FROM NEW.adjustment_amount
                OR OLD.gateway_fee_amount IS DISTINCT FROM NEW.gateway_fee_amount
                OR OLD.net_payout_amount IS DISTINCT FROM NEW.net_payout_amount
                OR OLD.approved_at IS DISTINCT FROM NEW.approved_at
                OR OLD.approved_by_user_id IS DISTINCT FROM NEW.approved_by_user_id
            ) THEN
                RAISE EXCEPTION 'Approved settlement % financial amounts and approval metadata cannot be modified', OLD.id;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_seller_settlements_lifecycle ON seller_settlements;
        CREATE TRIGGER trg_seller_settlements_lifecycle
        BEFORE UPDATE OR DELETE ON seller_settlements
        FOR EACH ROW
        EXECUTE FUNCTION enforce_seller_settlement_lifecycle();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION record_seller_settlement_failure_tx()
        RETURNS trigger AS $$
        BEGIN
            IF OLD.status IN ('pending', 'approved') AND NEW.status = 'failed' THEN
                PERFORM set_config(
                    'commerce.fs_' || replace(NEW.id::text, '-', ''),
                    txid_current()::text || ':' || NEW.xmin::text,
                    true
                );
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_seller_settlements_failure_after ON seller_settlements;
        CREATE TRIGGER trg_seller_settlements_failure_after
        AFTER UPDATE ON seller_settlements
        FOR EACH ROW
        EXECUTE FUNCTION record_seller_settlement_failure_tx();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION ensure_failed_settlement_items_released()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.status = 'failed' AND EXISTS (
                SELECT 1
                FROM seller_settlement_items
                WHERE settlement_id = NEW.id
                  AND is_active = true
            ) THEN
                RAISE EXCEPTION 'Cannot commit failed settlement % while active settlement items remain unreleased', NEW.id;
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_seller_settlements_failure_items_released ON seller_settlements;
        CREATE CONSTRAINT TRIGGER trg_seller_settlements_failure_items_released
        AFTER UPDATE ON seller_settlements
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION ensure_failed_settlement_items_released();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_seller_settlement_item_integrity()
        RETURNS trigger AS $$
        DECLARE
            v_settlement RECORD;
            v_ledger RECORD;
            v_expected_marker TEXT;
            v_actual_marker TEXT;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'seller_settlement_items records are historical and cannot be deleted (item id: %)', OLD.id;
            END IF;

            IF TG_OP = 'INSERT' THEN
                SELECT id, business_id, currency, status
                  INTO v_settlement
                  FROM seller_settlements
                 WHERE id = NEW.settlement_id
                 FOR SHARE;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Parent settlement % not found', NEW.settlement_id;
                END IF;

                IF v_settlement.status <> 'pending' THEN
                    RAISE EXCEPTION 'Cannot attach item to settlement % in status %; settlement must be pending',
                        v_settlement.id, v_settlement.status;
                END IF;

                SELECT id, business_id, currency, entry_type
                  INTO v_ledger
                  FROM seller_ledger_entries
                 WHERE id = NEW.ledger_entry_id;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Ledger entry % not found', NEW.ledger_entry_id;
                END IF;

                IF v_ledger.entry_type = 'settlement_payout' THEN
                    RAISE EXCEPTION 'settlement_payout ledger entry % cannot be attached to a settlement item',
                        v_ledger.id;
                END IF;

                IF v_ledger.business_id <> v_settlement.business_id THEN
                    RAISE EXCEPTION 'Cross-business settlement item rejected: ledger business_id % != settlement business_id %',
                        v_ledger.business_id, v_settlement.business_id;
                END IF;

                IF upper(v_ledger.currency) <> upper(v_settlement.currency) THEN
                    RAISE EXCEPTION 'Cross-currency settlement item rejected: ledger currency % != settlement currency %',
                        v_ledger.currency, v_settlement.currency;
                END IF;

                IF NEW.is_active IS NOT TRUE OR NEW.released_at IS NOT NULL THEN
                    RAISE EXCEPTION 'New settlement item must start with is_active = true and released_at IS NULL';
                END IF;

                RETURN NEW;
            END IF;

            -- TG_OP = 'UPDATE'
            IF OLD.id IS DISTINCT FROM NEW.id
               OR OLD.settlement_id IS DISTINCT FROM NEW.settlement_id
               OR OLD.ledger_entry_id IS DISTINCT FROM NEW.ledger_entry_id
               OR OLD.created_at IS DISTINCT FROM NEW.created_at THEN
                RAISE EXCEPTION 'seller_settlement_items identity and foreign keys cannot be modified (item id: %)', OLD.id;
            END IF;

            IF OLD.is_active IS FALSE THEN
                RAISE EXCEPTION 'Released settlement item % is immutable and cannot be modified or reactivated', OLD.id;
            END IF;

            IF NEW.is_active IS TRUE THEN
                RAISE EXCEPTION 'Active settlement item % cannot be modified except when releasing upon parent failure', OLD.id;
            END IF;

            IF NEW.released_at IS NULL THEN
                RAISE EXCEPTION 'Releasing settlement item % requires released_at timestamp', OLD.id;
            END IF;

            SELECT id, status, xmin::text AS xid_text
              INTO v_settlement
              FROM seller_settlements
             WHERE id = NEW.settlement_id;

            IF NOT FOUND OR v_settlement.status <> 'failed' THEN
                RAISE EXCEPTION 'Invalid settlement item release for item %: parent settlement % is not in failed status',
                    OLD.id, NEW.settlement_id;
            END IF;

            v_expected_marker := txid_current()::text || ':' || v_settlement.xid_text;
            v_actual_marker := current_setting('commerce.fs_' || replace(NEW.settlement_id::text, '-', ''), true);
            IF v_actual_marker IS DISTINCT FROM v_expected_marker THEN
                RAISE EXCEPTION 'Invalid settlement item release for item %: release must occur in the same transaction as parent settlement failure transition',
                    OLD.id;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_seller_settlement_items_integrity ON seller_settlement_items;
        CREATE TRIGGER trg_seller_settlement_items_integrity
        BEFORE INSERT OR UPDATE OR DELETE ON seller_settlement_items
        FOR EACH ROW
        EXECUTE FUNCTION enforce_seller_settlement_item_integrity();
        """
    )

    # ------------------------------------------------------------------
    # 5. Dedicated settlement_audit_outbox table
    # ------------------------------------------------------------------
    op.create_table(
        "settlement_audit_outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=180), nullable=False),
        sa.Column("settlement_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("business_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("ledger_entry_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("admin_user_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("action_type", sa.String(length=40), nullable=False),
        sa.Column("previous_status", sa.String(length=30), nullable=True),
        sa.Column("resulting_status", sa.String(length=30), nullable=True),
        sa.Column("outcome", sa.String(length=50), nullable=False),
        sa.Column("error_classification", sa.String(length=100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("sanitized_metadata", sa.JSON(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_settlement_audit_outbox_attempt_count_non_negative",
        ),
        sa.CheckConstraint(
            "action_type IN ('settlement_create', 'settlement_approve', "
            "'settlement_pay', 'settlement_fail', 'settlement_reverse', 'seller_adjustment')",
            name="ck_settlement_audit_outbox_action_type_valid",
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"],
            ["seller_settlements.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["business_id"],
            ["businesses.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ledger_entry_id"],
            ["seller_ledger_entries.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_settlement_audit_outbox_idempotency_key",
        ),
    )
    op.create_index(
        "ix_settlement_audit_outbox_pending",
        "settlement_audit_outbox",
        ["delivered_at", "occurred_at", "id"],
    )
    op.create_index(
        "ix_settlement_audit_outbox_settlement_created",
        "settlement_audit_outbox",
        ["settlement_id", "created_at"],
    )
    op.create_index(
        "ix_settlement_audit_outbox_business_created",
        "settlement_audit_outbox",
        ["business_id", "created_at"],
    )


def downgrade() -> None:
    """
    Revert Phase 5A settlement hardening only when doing so cannot silently discard
    settlement audit records, released/reused failed settlement item history, or new metadata.
    """
    bind = op.get_bind()

    outbox_count = bind.execute(
        sa.text("SELECT COUNT(*) FROM settlement_audit_outbox")
    ).scalar_one()
    if outbox_count > 0:
        raise RuntimeError(
            "Cannot downgrade n1c2d3e4f5a6 while settlement_audit_outbox contains records"
        )

    dup_item_claims = bind.execute(
        sa.text(
            """
            SELECT COUNT(*) FROM (
                SELECT ledger_entry_id
                FROM seller_settlement_items
                GROUP BY ledger_entry_id
                HAVING COUNT(*) > 1
            ) dup
            """
        )
    ).scalar_one()
    if dup_item_claims > 0:
        raise RuntimeError(
            "Cannot downgrade n1c2d3e4f5a6: seller_settlement_items contains reused ledger_entry_id rows incompatible with unconditional uniqueness"
        )

    released_items = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM seller_settlement_items WHERE is_active = false"
        )
    ).scalar_one()
    if released_items > 0:
        raise RuntimeError(
            "Cannot downgrade n1c2d3e4f5a6 while released settlement items (is_active = false) exist; downgrading would silently re-lock failed funds"
        )

    new_settlement_metadata = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM seller_settlements
            WHERE idempotency_key IS NOT NULL
               OR created_by_user_id IS NOT NULL
               OR failed_by_user_id IS NOT NULL
               OR failed_at IS NOT NULL
               OR failure_reason IS NOT NULL
            """
        )
    ).scalar_one()
    if new_settlement_metadata > 0:
        raise RuntimeError(
            "Cannot downgrade n1c2d3e4f5a6 while seller_settlements contains Phase 5A metadata (idempotency keys, actors, or failure reasons)"
        )

    # Drop audit outbox table
    op.drop_index(
        "ix_settlement_audit_outbox_business_created",
        table_name="settlement_audit_outbox",
    )
    op.drop_index(
        "ix_settlement_audit_outbox_settlement_created",
        table_name="settlement_audit_outbox",
    )
    op.drop_index(
        "ix_settlement_audit_outbox_pending",
        table_name="settlement_audit_outbox",
    )
    op.drop_table("settlement_audit_outbox")

    # Drop triggers and trigger functions
    op.execute(
        "DROP TRIGGER IF EXISTS trg_seller_settlement_items_integrity ON seller_settlement_items;"
    )
    op.execute("DROP FUNCTION IF EXISTS enforce_seller_settlement_item_integrity();")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_seller_settlements_failure_items_released ON seller_settlements;"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS ensure_failed_settlement_items_released();"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_seller_settlements_failure_after ON seller_settlements;"
    )
    op.execute("DROP FUNCTION IF EXISTS record_seller_settlement_failure_tx();")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_seller_settlements_lifecycle ON seller_settlements;"
    )
    op.execute("DROP FUNCTION IF EXISTS enforce_seller_settlement_lifecycle();")

    # Restore seller_settlement_items schema
    op.drop_index(
        "ix_seller_settlement_items_settlement_active",
        table_name="seller_settlement_items",
    )
    op.drop_index(
        "uq_seller_settlement_items_active_ledger_entry",
        table_name="seller_settlement_items",
    )
    op.drop_constraint(
        "uq_seller_settlement_items_settlement_entry",
        "seller_settlement_items",
        type_="unique",
    )
    op.drop_constraint(
        "ck_seller_settlement_item_release_state",
        "seller_settlement_items",
        type_="check",
    )
    op.drop_constraint(
        "seller_settlement_items_settlement_id_fkey",
        "seller_settlement_items",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "seller_settlement_items_settlement_id_fkey",
        "seller_settlement_items",
        "seller_settlements",
        ["settlement_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "seller_settlement_items_ledger_entry_id_key",
        "seller_settlement_items",
        ["ledger_entry_id"],
    )
    op.drop_column("seller_settlement_items", "released_at")
    op.drop_column("seller_settlement_items", "is_active")

    # Restore seller_settlements schema
    op.drop_index(
        "uq_seller_settlements_confirmed_payout_reference",
        table_name="seller_settlements",
    )
    op.drop_index(
        "uq_seller_settlements_business_idempotency_key",
        table_name="seller_settlements",
    )
    op.drop_constraint(
        "ck_seller_settlement_status_metadata_consistent",
        "seller_settlements",
        type_="check",
    )
    op.drop_constraint(
        "ck_seller_settlement_currency_iso",
        "seller_settlements",
        type_="check",
    )
    op.drop_constraint(
        "ck_seller_settlement_version_positive",
        "seller_settlements",
        type_="check",
    )
    op.drop_column("seller_settlements", "is_legacy")
    op.drop_column("seller_settlements", "version")
    op.drop_column("seller_settlements", "failure_reason")
    op.drop_column("seller_settlements", "failed_at")
    op.drop_constraint(
        "fk_seller_settlements_failed_by_user_id",
        "seller_settlements",
        type_="foreignkey",
    )
    op.drop_column("seller_settlements", "failed_by_user_id")
    op.drop_constraint(
        "fk_seller_settlements_created_by_user_id",
        "seller_settlements",
        type_="foreignkey",
    )
    op.drop_column("seller_settlements", "created_by_user_id")
    op.drop_column("seller_settlements", "idempotency_key")

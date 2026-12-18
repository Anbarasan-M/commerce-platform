"""add user roles and seller lifecycle

Revision ID: d1a2b3c4d5e6
Revises: c4d9a1e2f301
Create Date: 2026-12-18 12:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "d1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "c4d9a1e2f301"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add user_roles table, business seller lifecycle columns, and nullable category business_id."""
    op.create_table(
        "user_roles",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(length=30), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('CUSTOMER', 'SELLER', 'MARKETPLACE_ADMIN')",
            name="ck_user_role_valid",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "role", name="uq_user_role"),
    )
    op.create_index(
        "ix_user_roles_user_id",
        "user_roles",
        ["user_id"],
        unique=False,
    )

    # Preserve existing businesses as approved sellers.
    op.add_column(
        "businesses",
        sa.Column(
            "approval_status",
            sa.String(length=30),
            server_default="approved",
            nullable=False,
        ),
    )
    op.add_column(
        "businesses",
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "businesses",
        sa.Column(
            "approved_by_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.add_column(
        "businesses",
        sa.Column("rejection_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "businesses",
        sa.Column(
            "default_commission_rate",
            sa.Numeric(precision=5, scale=4),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_businesses_approved_by_user_id",
        "businesses",
        "users",
        ["approved_by_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_business_approval_status_valid",
        "businesses",
        "approval_status IN ('pending', 'approved', 'suspended', 'rejected')",
    )
    op.create_check_constraint(
        "ck_business_commission_rate_range",
        "businesses",
        "default_commission_rate IS NULL OR (default_commission_rate >= 0 AND default_commission_rate <= 1)",
    )

    # Allow global marketplace categories (business_id IS NULL).
    op.alter_column(
        "categories",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.create_index(
        "ix_categories_global_slug",
        "categories",
        ["slug"],
        unique=True,
        postgresql_where=sa.text("business_id IS NULL"),
    )


def downgrade() -> None:
    """Revert user_roles, business seller lifecycle columns, and nullable category business_id."""
    op.drop_index("ix_categories_global_slug", table_name="categories")
    op.alter_column(
        "categories",
        "business_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

    op.drop_constraint(
        "ck_business_commission_rate_range",
        "businesses",
        type_="check",
    )
    op.drop_constraint(
        "ck_business_approval_status_valid",
        "businesses",
        type_="check",
    )
    op.drop_constraint(
        "fk_businesses_approved_by_user_id",
        "businesses",
        type_="foreignkey",
    )
    op.drop_column("businesses", "default_commission_rate")
    op.drop_column("businesses", "rejection_reason")
    op.drop_column("businesses", "approved_by_user_id")
    op.drop_column("businesses", "approved_at")
    op.drop_column("businesses", "approval_status")

    op.drop_index("ix_user_roles_user_id", table_name="user_roles")
    op.drop_table("user_roles")

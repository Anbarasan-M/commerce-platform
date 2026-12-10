"""add return_id to refunds

Revision ID: 172ecff38b60
Revises: 62c1a02c4532
Create Date: 2026-12-10 20:55:10.562156

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '172ecff38b60'
down_revision: Union[str, Sequence[str], None] = '62c1a02c4532'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('refunds', sa.Column('return_id', sa.UUID(), nullable=True))
    op.create_index('ix_refunds_return_id', 'refunds', ['return_id'], unique=False)
    op.create_foreign_key(
        'fk_refunds_return_id',
        'refunds',
        'returns',
        ['return_id'],
        ['id'],
        ondelete='RESTRICT',
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('fk_refunds_return_id', 'refunds', type_='foreignkey')
    op.drop_index('ix_refunds_return_id', table_name='refunds')
    op.drop_column('refunds', 'return_id')

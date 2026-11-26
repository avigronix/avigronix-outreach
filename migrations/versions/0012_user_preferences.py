"""user email preferences: signature and test address

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-26 21:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('signature', sa.Text(), server_default='', nullable=False))
    op.add_column('users', sa.Column('test_email', sa.String(length=255), server_default='', nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'test_email')
    op.drop_column('users', 'signature')

"""alert email addresses and the mailbox alerts are sent from, on the Settings page

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-17 16:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('settings', sa.Column('alert_emails', sa.String(length=500), server_default='', nullable=False))
    op.add_column('settings', sa.Column('alert_mailbox_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key('settings_alert_mailbox_id_fkey', 'settings', 'mailboxes', ['alert_mailbox_id'], ['id'],
                          ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('settings_alert_mailbox_id_fkey', 'settings', type_='foreignkey')
    op.drop_column('settings', 'alert_mailbox_id')
    op.drop_column('settings', 'alert_emails')

"""user-based data: lead creator, sender access per user, reply mailboxes set up in the UI

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-17 13:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def timestamps() -> list[sa.Column]:
    return [
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    ]


def upgrade() -> None:
    op.add_column('leads', sa.Column('created_by', sa.BigInteger(), nullable=True))
    op.create_foreign_key('leads_created_by_fkey', 'leads', 'users', ['created_by'], ['id'])
    op.create_index('ix_leads_created_by', 'leads', ['created_by'])

    op.create_table(
        'sender_users',
        sa.Column('sender_id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        *timestamps(),
        sa.ForeignKeyConstraint(['sender_id'], ['senders.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('sender_id', 'user_id'),
    )
    op.create_index('ix_sender_users_user_id', 'sender_users', ['user_id'])

    op.create_table(
        'mailboxes',
        sa.Column('email', sa.String(length=320), nullable=False),
        sa.Column('imap_host', sa.String(length=255), nullable=False),
        sa.Column('imap_port', sa.Integer(), nullable=False),
        sa.Column('smtp_host', sa.String(length=255), nullable=False),
        sa.Column('smtp_port', sa.Integer(), nullable=False),
        sa.Column('username', sa.String(length=320), nullable=False),
        sa.Column('password_enc', sa.Text(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        *timestamps(),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email'),
    )
    op.create_table(
        'mailbox_users',
        sa.Column('mailbox_id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        *timestamps(),
        sa.ForeignKeyConstraint(['mailbox_id'], ['mailboxes.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('mailbox_id', 'user_id'),
    )
    op.create_index('ix_mailbox_users_user_id', 'mailbox_users', ['user_id'])

    # Existing data belongs to whoever brought it in (agreed 17 Dec 2026); unknown → admin only.
    op.execute("""
        UPDATE leads SET created_by = i.uploaded_by
        FROM lead_imports i WHERE leads.import_id = i.id AND i.uploaded_by IS NOT NULL
    """)
    op.execute("UPDATE leads SET owner_id = created_by WHERE owner_id IS NULL AND created_by IS NOT NULL")
    # Managers keep the senders their campaigns already use.
    op.execute("""
        INSERT INTO sender_users (sender_id, user_id)
        SELECT DISTINCT cs.sender_id, c.created_by
        FROM campaign_senders cs
        JOIN campaigns c ON c.id = cs.campaign_id
        JOIN users u ON u.id = c.created_by
        WHERE u.role <> 'admin'
        ON CONFLICT DO NOTHING
    """)


def downgrade() -> None:
    op.drop_index('ix_mailbox_users_user_id', table_name='mailbox_users')
    op.drop_table('mailbox_users')
    op.drop_table('mailboxes')
    op.drop_index('ix_sender_users_user_id', table_name='sender_users')
    op.drop_table('sender_users')
    op.drop_index('ix_leads_created_by', table_name='leads')
    op.drop_constraint('leads_created_by_fkey', 'leads', type_='foreignkey')
    op.drop_column('leads', 'created_by')

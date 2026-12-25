"""add return_ticket_file and return_has_ticket to vr_requests

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-25 11:45:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'f7a8b9c0d1e2'
down_revision = 'e6f7a8b9c0d1'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if insp.has_table('vr_requests'):
        cols = {c['name'] for c in insp.get_columns('vr_requests')}
        with op.batch_alter_table('vr_requests') as batch:
            if 'return_ticket_file' not in cols:
                batch.add_column(sa.Column('return_ticket_file', sa.String(length=255), nullable=True))
            if 'return_has_ticket' not in cols:
                batch.add_column(sa.Column('return_has_ticket', sa.Boolean(), nullable=True))


def downgrade():
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if insp.has_table('vr_requests'):
        cols = {c['name'] for c in insp.get_columns('vr_requests')}
        with op.batch_alter_table('vr_requests') as batch:
            if 'return_has_ticket' in cols:
                batch.drop_column('return_has_ticket')
            if 'return_ticket_file' in cols:
                batch.drop_column('return_ticket_file')

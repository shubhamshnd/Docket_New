"""add vr_personal_locations table for separate Personal Pickup & Drop master

Revision ID: e6f7a8b9c0d1
Revises: 9e8d7c6b5a4f
Create Date: 2026-12-23 15:25:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'e6f7a8b9c0d1'
down_revision = '9e8d7c6b5a4f'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if not insp.has_table('vr_personal_locations'):
        op.create_table(
            'vr_personal_locations',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('site_id', sa.Integer(), sa.ForeignKey('sites.id', ondelete='SET NULL'), nullable=True),
            sa.Column('point_name', sa.String(length=150), nullable=False),
            sa.Column('city', sa.String(length=100), nullable=True),
            sa.Column('state', sa.String(length=100), nullable=True),
            sa.Column('location_type', sa.String(length=50), nullable=False, server_default='Domestic'),
            sa.Column('ticket_required', sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        )
        op.create_index('ix_vr_personal_locations_site_id', 'vr_personal_locations', ['site_id'])


def downgrade():
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if insp.has_table('vr_personal_locations'):
        op.drop_table('vr_personal_locations')

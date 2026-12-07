"""add other_apps tables

Revision ID: 9c0d1e2f3a4b
Revises: 8b9c0d1e2f3a
Create Date: 2026-12-07 15:55:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = '9c0d1e2f3a4b'
down_revision = '8b9c0d1e2f3a'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'other_apps_items',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('site_id', sa.Integer(), sa.ForeignKey('sites.id', ondelete='CASCADE'), nullable=False),
        sa.Column('code', sa.String(length=10), nullable=False),
        sa.Column('name', sa.String(length=150), nullable=False),
        sa.Column('url', sa.String(length=500), nullable=False),
        sa.Column('color', sa.String(length=20), nullable=False),
        sa.Column('sort_order', sa.Integer(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('site_id', 'name'),
    )
    op.create_index('ix_other_apps_items_site_id', 'other_apps_items', ['site_id'])

    op.create_table(
        'other_apps_grants',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('external_app_id', sa.Integer(), sa.ForeignKey('other_apps_items.id', ondelete='CASCADE'), nullable=False),
        sa.Column('subject_type', sa.String(length=20), nullable=False),
        sa.Column('subject_value', sa.String(length=150), nullable=False),
        sa.UniqueConstraint('external_app_id', 'subject_type', 'subject_value'),
    )
    op.create_index('ix_other_apps_grants_external_app_id', 'other_apps_grants', ['external_app_id'])


def downgrade():
    op.drop_index('ix_other_apps_grants_external_app_id', table_name='other_apps_grants')
    op.drop_table('other_apps_grants')
    op.drop_index('ix_other_apps_items_site_id', table_name='other_apps_items')
    op.drop_table('other_apps_items')

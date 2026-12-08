"""add icon_file to other_apps_items

Revision ID: 1a2b3c4d5e6f
Revises: 9c0d1e2f3a4b
Create Date: 2026-12-08 11:25:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = '1a2b3c4d5e6f'
down_revision = '9c0d1e2f3a4b'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    cols = {col["name"] for col in sa.inspect(conn).get_columns("other_apps_items")}
    if "icon_file" not in cols:
        with op.batch_alter_table("other_apps_items") as batch:
            batch.add_column(sa.Column("icon_file", sa.String(length=255), nullable=False, server_default=""))


def downgrade():
    conn = op.get_bind()
    cols = {col["name"] for col in sa.inspect(conn).get_columns("other_apps_items")}
    if "icon_file" in cols:
        with op.batch_alter_table("other_apps_items") as batch:
            batch.drop_column("icon_file")

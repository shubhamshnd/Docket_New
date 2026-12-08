"""add employee_sites many-to-many table

Revision ID: 2b3c4d5e6f7a
Revises: 1a2b3c4d5e6f
Create Date: 2026-12-08 16:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = '2b3c4d5e6f7a'
down_revision = '1a2b3c4d5e6f'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if not insp.has_table('employee_sites'):
        op.create_table(
            'employee_sites',
            sa.Column('employee_id', sa.String(length=50), sa.ForeignKey('employees.employee_id', ondelete='CASCADE'), primary_key=True),
            sa.Column('site_id', sa.Integer(), sa.ForeignKey('sites.id', ondelete='CASCADE'), primary_key=True),
        )
        op.create_index('ix_employee_sites_site_id', 'employee_sites', ['site_id'])
    conn.execute(sa.text(
        "INSERT INTO employee_sites (employee_id, site_id) "
        "SELECT e.employee_id, e.site_id FROM employees e "
        "WHERE e.site_id IS NOT NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM employee_sites es "
        "  WHERE es.employee_id = e.employee_id AND es.site_id = e.site_id"
        ")"
    ))


def downgrade():
    conn = op.get_bind()
    if sa.inspect(conn).has_table('employee_sites'):
        op.drop_table('employee_sites')

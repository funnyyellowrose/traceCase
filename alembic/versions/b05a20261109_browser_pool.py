"""Shared database browser admission pool."""

import sqlalchemy as sa
from alembic import op

revision = "b05a20261109"
down_revision = "b04a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("browser_pool", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("capacity", sa.Integer(), nullable=False),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("leases", sa.JSON(), nullable=False))


def downgrade():
    op.drop_table("browser_pool")

"""Add nullable versioned execution diagnosis; preserve historical rows."""

import sqlalchemy as sa
from alembic import op

revision = "b03d1a6e2026"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("run_result", sa.Column("diagnosis", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("run_result", "diagnosis")

"""C05 nullable actual execution capability snapshots; no historical inference."""
from alembic import op
import sqlalchemy as sa

revision = "c05a20261112"
down_revision = "c03a20261112"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("run_result", "run_attempt"):
        op.add_column(table, sa.Column("execution_modes", sa.JSON(), nullable=True))


def downgrade():
    for table in ("run_result", "run_attempt"):
        op.drop_column(table, "execution_modes")

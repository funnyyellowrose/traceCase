"""C03 terminal provenance, assertion contracts and versioned verdicts."""
from alembic import op
import sqlalchemy as sa

revision = "c03a20261112"
down_revision = "b22a20261111"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_case", sa.Column("assertions", sa.JSON(), nullable=True))
    for table in ("run_result", "run_attempt"):
        op.add_column(table, sa.Column("verdict", sa.JSON(), nullable=True))
        op.add_column(table, sa.Column("terminal_evidence", sa.JSON(), nullable=True))


def downgrade():
    for table in ("run_result", "run_attempt"):
        op.drop_column(table, "terminal_evidence")
        op.drop_column(table, "verdict")
    op.drop_column("test_case", "assertions")

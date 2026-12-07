"""B12 bounded execution observations, independent of execution attempts."""
import sqlalchemy as sa
from alembic import op

revision = "b12a20261110"
down_revision = "b11a20261110"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("execution_trace",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("run.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(200), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False))
    for name in ("run_id", "case_id", "state"):
        op.create_index(f"ix_execution_trace_{name}", "execution_trace", [name])


def downgrade():
    op.drop_table("execution_trace")

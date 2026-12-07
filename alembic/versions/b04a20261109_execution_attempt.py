"""Independent execution attempts and credential-free snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "b04a20261109"
down_revision = "b03d1a6e2026"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "run_attempt",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("result_id", sa.Integer(), sa.ForeignKey("run_result.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("trigger", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("worker_id", sa.String(255), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("snapshot_hash", sa.String(64), nullable=False),
        sa.Column("video_url", sa.String(2048)), sa.Column("trace_url", sa.String(2048)),
        sa.Column("steps", sa.JSON()), sa.Column("diagnostics", sa.JSON()),
        sa.Column("diagnosis", sa.JSON()), sa.Column("judge_reason", sa.Text()),
        sa.Column("final_answer", sa.Text()), sa.Column("error", sa.Text()),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("result_id", "number", name="uq_attempt_result_number"),
    )
    op.create_index("ix_run_attempt_result_id", "run_attempt", ["result_id"])


def downgrade():
    op.drop_table("run_attempt")

"""Persist B21 analysis checkpoints and public results."""

from alembic import op
import sqlalchemy as sa

revision = "b21a20261111"
down_revision = "b20a20261111"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fault_analysis",
        sa.Column(
            "result_id",
            sa.Integer(),
            sa.ForeignKey("run_result.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("checkpoint", sa.JSON(), nullable=False),
        sa.Column("view", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("fault_analysis")

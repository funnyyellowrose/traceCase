"""B20 project memory and per-run decisions."""

from alembic import op
import sqlalchemy as sa

revision = "b20a20261111"
down_revision = "b19a20261110"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "project_memory",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rule", sa.JSON(), nullable=False),
        sa.Column("source", sa.JSON(), nullable=False),
        sa.Column("review", sa.JSON()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_project_memory_project_id", "project_memory", ["project_id"])
    op.create_table(
        "run_memory",
        sa.Column(
            "run_id", sa.Integer(), sa.ForeignKey("run.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("selected", sa.JSON(), nullable=False),
        sa.Column("applied", sa.JSON()),
    )


def downgrade():
    op.drop_table("run_memory")
    op.drop_table("project_memory")

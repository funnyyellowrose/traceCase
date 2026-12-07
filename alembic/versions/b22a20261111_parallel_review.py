"""B22 independently stored report reviews."""

from alembic import op
import sqlalchemy as sa

revision = "b22a20261111"
down_revision = "b21a20261111"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "parallel_review",
        sa.Column(
            "result_id",
            sa.Integer(),
            sa.ForeignKey("run_result.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("identity", sa.String(32), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("view", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("parallel_review")

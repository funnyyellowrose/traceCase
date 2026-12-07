"""B06 durable scheduling tickets and serialized admission state."""
import sqlalchemy as sa
from alembic import op

revision = "b06a20261109"
down_revision = "b05a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("scheduler_state", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("cursor", sa.Integer(), nullable=False))
    op.create_table("scheduled_case", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("run_id", sa.Integer(), nullable=False),
                    sa.Column("project_id", sa.Integer(), nullable=False),
                    sa.Column("case_id", sa.Integer(), nullable=False),
                    sa.Column("state", sa.String(20), nullable=False),
                    sa.Column("reason", sa.String(80), nullable=True),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.UniqueConstraint("run_id", "case_id"))
    for name in ("run_id", "project_id", "state"):
        op.create_index(f"ix_scheduled_case_{name}", "scheduled_case", [name])


def downgrade():
    op.drop_table("scheduled_case")
    op.drop_table("scheduler_state")

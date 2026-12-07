"""B11 durable cancellation requests and per-execution cleanup ownership."""
import sqlalchemy as sa
from alembic import op

revision = "b11a20261110"
down_revision = "b10a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("cancellation_request",
        sa.Column("run_id", sa.Integer(), primary_key=True),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table("cancellation_case",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("owner", sa.String(200), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(80), nullable=True),
        sa.Column("resolution", sa.JSON(), nullable=True),
        sa.UniqueConstraint("run_id", "case_id"))
    for name in ("run_id", "state", "expires_at"):
        op.create_index(f"ix_cancellation_case_{name}", "cancellation_case", [name])


def downgrade():
    op.drop_table("cancellation_case")
    op.drop_table("cancellation_request")

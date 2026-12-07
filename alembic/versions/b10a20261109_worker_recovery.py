"""B10 execution ownership, risk declarations and auditable recovery decisions."""
import sqlalchemy as sa
from alembic import op

revision = "b10a20261109"
down_revision = "b09a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("recovery_policy",
        sa.Column("run_id", sa.Integer(), primary_key=True),
        sa.Column("safety", sa.String(16), nullable=False),
        sa.Column("source_execution", sa.String(32), nullable=True, unique=True),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("case_hashes", sa.JSON(), nullable=False))
    op.create_table("recovery_execution",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("case_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("safety", sa.String(16), nullable=False),
        sa.Column("owner", sa.String(200), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(80), nullable=True),
        sa.Column("retry_run_id", sa.Integer(), nullable=True),
        sa.Column("resolution", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("run_id", "case_id"))
    for name in ("run_id", "state", "expires_at"):
        op.create_index(f"ix_recovery_execution_{name}", "recovery_execution", [name])


def downgrade():
    op.drop_table("recovery_execution")
    op.drop_table("recovery_policy")

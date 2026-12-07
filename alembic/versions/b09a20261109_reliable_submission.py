"""B09 transactional submission and immutable per-case delivery identities."""
import sqlalchemy as sa
from alembic import op

revision = "b09a20261109"
down_revision = "b08a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("submission_gate", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("revision", sa.Integer(), nullable=False))
    op.create_table("run_submission", sa.Column("id", sa.String(32), primary_key=True),
                    sa.Column("key_hash", sa.String(64), nullable=True, unique=True),
                    sa.Column("fingerprint", sa.String(64), nullable=False),
                    sa.Column("run_id", sa.Integer(), nullable=True, unique=True),
                    sa.Column("mode", sa.String(16), nullable=False),
                    sa.Column("response", sa.JSON(), nullable=True),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("delivery_case", sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
                    sa.Column("submission_id", sa.String(32), nullable=False),
                    sa.Column("run_id", sa.Integer(), nullable=False),
                    sa.Column("case_id", sa.Integer(), nullable=False),
                    sa.Column("case_created_at", sa.DateTime(timezone=True), nullable=True),
                    sa.Column("mode", sa.String(16), nullable=False),
                    sa.Column("state", sa.String(20), nullable=False),
                    sa.Column("publish_token", sa.String(32), nullable=True),
                    sa.Column("execution_token", sa.String(32), nullable=True),
                    sa.Column("attempts", sa.Integer(), nullable=False),
                    sa.Column("next_at", sa.DateTime(timezone=True), nullable=False),
                    sa.Column("error", sa.String(80), nullable=True),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.UniqueConstraint("run_id", "case_id"), sqlite_autoincrement=True)
    for name in ("submission_id", "run_id", "state", "next_at"):
        op.create_index(f"ix_delivery_case_{name}", "delivery_case", [name])


def downgrade():
    op.drop_table("delivery_case")
    op.drop_table("run_submission")
    op.drop_table("submission_gate")

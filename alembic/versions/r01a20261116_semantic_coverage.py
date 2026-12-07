"""Append-only semantic coverage facts saved with the existing case review."""
from alembic import op
import sqlalchemy as sa

revision = "r01a20261116"
down_revision = "e02e0320261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("case_coverage_review",
        sa.Column("review_id", sa.String(32), sa.ForeignKey("product_review.id"), primary_key=True),
        sa.Column("case_version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False), sa.Column("sha256", sa.String(64), nullable=False))
    op.create_index("ix_case_coverage_review_case_version_id", "case_coverage_review", ["case_version_id"])
    if op.get_bind().dialect.name == "sqlite":
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER case_coverage_review_{action.lower()}_immutable BEFORE {action} ON case_coverage_review BEGIN SELECT RAISE(ABORT, 'PROTECTED_HISTORY'); END")
    else:
        op.execute("CREATE TRIGGER case_coverage_review_immutable BEFORE UPDATE OR DELETE ON case_coverage_review FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("RESTORE_MATCHING_COVERAGE_CHECKPOINT")

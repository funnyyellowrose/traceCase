"""C07 reviewed requirement drafts and immutable confirmed source snapshots."""
from alembic import op
import sqlalchemy as sa

revision = "c07a20261112"
down_revision = "c06a20261112"
branch_labels = depends_on = None


def upgrade():
    op.create_table("requirement_draft",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        *[sa.Column(name, sa.JSON(), nullable=False) for name in ("documents", "sources", "content", "metrics")],
        sa.Column("review", sa.JSON(), nullable=True),
        sa.Column("case_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_requirement_draft_project_id", "requirement_draft", ["project_id"])


def downgrade():
    op.drop_table("requirement_draft")

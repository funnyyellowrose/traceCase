"""B05 reversible tombstones; irreversible collection stays disabled."""
from alembic import op
import sqlalchemy as sa

revision = "d03b0520261115"
down_revision = "d02b0420261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("retention_record", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False), sa.Column("object_key", sa.String(1024), nullable=False),
        sa.Column("title", sa.String(300), nullable=False), sa.Column("state", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False), sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=False), sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("reason", sa.String(2000), nullable=False), sa.Column("history", sa.JSON(), nullable=False),
        sa.UniqueConstraint("project_id", "kind", "object_key"))
    op.create_index("ix_retention_record_project_id", "retention_record", ["project_id"])


def downgrade():
    op.drop_table("retention_record")

"""B06 durable dispatch generations and cross-worker admission gate."""
from alembic import op
import sqlalchemy as sa

revision = "d04b0620261115"
down_revision = "d03b0520261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("workflow_queue_gate", sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("epoch", sa.String(32), nullable=False), sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("configuration", sa.JSON(), nullable=False))
    op.create_table("workflow_dispatch", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False), sa.Column("epoch", sa.String(32), nullable=False),
        sa.Column("queue", sa.String(24), nullable=False), sa.Column("handler", sa.String(40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("state", sa.String(24), nullable=False),
        sa.Column("publish_owner", sa.String(64)), sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.String(120)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("stage_id", "generation"))
    op.create_index("ix_workflow_dispatch_stage_id", "workflow_dispatch", ["stage_id"])
    op.create_index("ix_workflow_dispatch_state", "workflow_dispatch", ["state"])


def downgrade():
    op.drop_table("workflow_dispatch")
    op.drop_table("workflow_queue_gate")

"""D03 persistent DAG, semantic resources and fair scheduling cursor."""
from alembic import op
import sqlalchemy as sa

revision = "d12d0320261115"
down_revision = "d11d0220261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("execution_flow", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("plan_id", sa.String(32), sa.ForeignKey("execution_plan.id"), nullable=False),
        sa.Column("descriptor", sa.JSON, nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("state", sa.String(24), nullable=False), sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "plan_id"):
        op.create_index(f"ix_execution_flow_{name}", "execution_flow", [name])
    op.create_table("execution_node", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("flow_id", sa.String(32), sa.ForeignKey("execution_flow.id"), nullable=False),
        sa.Column("key", sa.String(100), nullable=False), sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), unique=True),
        sa.Column("state", sa.String(24), nullable=False), sa.Column("reason", sa.String(200)),
        sa.Column("binding_ids", sa.JSON, nullable=False), sa.Column("outputs", sa.JSON, nullable=False),
        sa.Column("evidence_sealed", sa.Boolean, nullable=False), sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("reserved_until", sa.DateTime(timezone=True)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("flow_id", "key"))
    op.create_index("ix_execution_node_flow_id", "execution_node", ["flow_id"])
    op.create_table("execution_resource", sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(24), nullable=False), sa.Column("owners", sa.JSON, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.add_column("workflow_queue_gate", sa.Column("scheduler_state", sa.JSON, nullable=False, server_default="{}"))


def downgrade():
    raise RuntimeError("D03_RESTORE_MATCHING_CHECKPOINT")

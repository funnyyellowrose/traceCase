"""B04 durable shared budget and exact context manifests."""
from alembic import op
import sqlalchemy as sa

revision = "d02b0420261115"
down_revision = "d01b0320261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("workflow_context",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_workflow_context_stage_id", "workflow_context", ["stage_id"])
    op.create_table("workflow_budget",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workflow_id", sa.String(32), sa.ForeignKey("workflow_instance.id"), nullable=False),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id")),
        sa.Column("limits", sa.JSON(), nullable=False), sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False), sa.Column("reserved", sa.Integer(), nullable=False))
    op.create_index("ix_workflow_budget_workflow_id", "workflow_budget", ["workflow_id"])
    op.create_table("workflow_model_call",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("owner", sa.String(64), nullable=False), sa.Column("request_key", sa.String(100), nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("allowance", sa.Integer(), nullable=False),
        sa.Column("used_tokens", sa.Integer()), sa.Column("state", sa.String(20), nullable=False),
        sa.Column("context_id", sa.String(32), sa.ForeignKey("workflow_context.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_workflow_model_call_stage_id", "workflow_model_call", ["stage_id"])
    if op.get_bind().dialect.name == "sqlite":
        for action in ("update", "delete"):
            op.execute(f"CREATE TRIGGER workflow_context_{action}_immutable BEFORE {action} ON workflow_context "
                       "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    elif op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE TRIGGER workflow_context_immutable BEFORE UPDATE OR DELETE ON workflow_context "
                   "FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    for table in ("workflow_model_call", "workflow_budget", "workflow_context"):
        op.drop_table(table)

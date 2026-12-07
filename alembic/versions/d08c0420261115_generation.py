"""C04 immutable model responses, human draft publications and scoped design issues."""
from alembic import op
import sqlalchemy as sa

revision = "d08c0420261115"
down_revision = "d07c0320261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("workflow_response", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("call_id", sa.String(32), sa.ForeignKey("workflow_model_call.id"), nullable=False, unique=True),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("draft_publication", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_draft_publication_stage_id", "draft_publication", ["stage_id"])
    op.create_table("design_issue", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("question", sa.Text(), nullable=False), sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("scope", sa.JSON(), nullable=False), sa.Column("state", sa.String(24), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False), sa.Column("answer", sa.JSON()),
        sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "stage_id"):
        op.create_index("ix_design_issue_" + name, "design_issue", [name])
    for table in ("workflow_response", "draft_publication"):
        if op.get_bind().dialect.name == "sqlite":
            for action in ("update", "delete"):
                op.execute(f"CREATE TRIGGER {table}_{action}_immutable BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        else:
            op.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("C04_RESTORE_MATCHING_CHECKPOINT")

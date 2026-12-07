"""D05 trusted targets, durable verifier work and immutable evidence."""
from alembic import op
import sqlalchemy as sa

revision = "d10d0520261115"
down_revision = "d09c0620261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("execution_target", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("environment_id", sa.Integer, sa.ForeignKey("environment.id"), nullable=False, unique=True),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("configuration", sa.JSON, nullable=False),
        sa.Column("credentials", sa.Text, nullable=False), sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_execution_target_project_id", "execution_target", ["project_id"])
    op.create_table("execution_work", sa.Column("id", sa.String(32), sa.ForeignKey("workflow_stage.id"), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("plan_id", sa.String(32), sa.ForeignKey("execution_plan.id"), nullable=False),
        sa.Column("case_version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False),
        sa.Column("descriptor", sa.JSON, nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "plan_id"):
        op.create_index(f"ix_execution_work_{name}", "execution_work", [name])
    op.create_table("execution_evidence", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "stage_id"):
        op.create_index(f"ix_execution_evidence_{name}", "execution_evidence", [name])
    for action in ("update", "delete"):
        if op.get_bind().dialect.name == "sqlite":
            op.execute(f"CREATE TRIGGER execution_evidence_{action}_immutable BEFORE {action} ON execution_evidence BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    if op.get_bind().dialect.name != "sqlite":
        op.execute("CREATE TRIGGER execution_evidence_immutable BEFORE UPDATE OR DELETE ON execution_evidence FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("D05_RESTORE_MATCHING_CHECKPOINT")

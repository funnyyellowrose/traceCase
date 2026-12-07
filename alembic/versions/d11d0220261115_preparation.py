"""D02 isolated object bindings and durable preparation intent."""
from alembic import op
import sqlalchemy as sa

revision = "d11d0220261115"
down_revision = "d10d0520261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("execution_binding", sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("target_id", sa.String(32), sa.ForeignKey("execution_target.id"), nullable=False),
        sa.Column("plan_id", sa.String(32), sa.ForeignKey("execution_plan.id"), nullable=False),
        sa.Column("case_version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False),
        sa.Column("service_id", sa.String(32), sa.ForeignKey("delivery_service_job.id")),
        sa.Column("namespace", sa.String(64), nullable=False), sa.Column("object_id", sa.String(100)),
        sa.Column("state", sa.String(24), nullable=False), sa.Column("descriptor", sa.JSON, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("initial_facts", sa.JSON),
        sa.Column("consumers", sa.JSON, nullable=False), sa.Column("evidence_sealed", sa.Boolean, nullable=False),
        sa.Column("keep_on_failure", sa.Boolean, nullable=False), sa.Column("history", sa.JSON, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("request_key", sa.String(100), unique=True, nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("target_id", "object_id"))
    for name in ("project_id", "target_id", "plan_id"):
        op.create_index(f"ix_execution_binding_{name}", "execution_binding", [name])


def downgrade():
    raise RuntimeError("D02_RESTORE_MATCHING_CHECKPOINT")

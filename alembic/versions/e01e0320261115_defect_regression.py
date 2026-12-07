"""E01-E03 protected defects, independent retests and immutable human decisions."""
from alembic import op
import sqlalchemy as sa

revision = "e01e0320261115"
down_revision = "d12d0320261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("delivery_defect",
        sa.Column("issue_id", sa.Integer, sa.ForeignKey("issue.id"), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("source", sa.JSON, nullable=False), sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("classification", sa.String(24), nullable=False),
        sa.Column("state", sa.String(24), nullable=False), sa.Column("fixed_build", sa.String(200)))
    op.create_index("ix_delivery_defect_project_id", "delivery_defect", ["project_id"])
    op.create_table("delivery_decision",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("subject", sa.String(100), nullable=False), sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("request_key", sa.String(100), nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "subject"):
        op.create_index(f"ix_delivery_decision_{name}", "delivery_decision", [name])
    op.create_table("defect_retest",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("issue_id", sa.Integer, sa.ForeignKey("issue.id"), nullable=False),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("project.id"), nullable=False),
        sa.Column("plan_id", sa.String(32), sa.ForeignKey("execution_plan.id"), nullable=False),
        sa.Column("case_version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False),
        sa.Column("build_id", sa.String(200), nullable=False),
        sa.Column("binding_id", sa.String(32), sa.ForeignKey("execution_binding.id"), nullable=False, unique=True),
        sa.Column("flow_id", sa.String(32), sa.ForeignKey("execution_flow.id"), unique=True),
        sa.Column("revision", sa.Integer, nullable=False), sa.Column("request_key", sa.String(100), nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "issue_id"):
        op.create_index(f"ix_defect_retest_{name}", "defect_retest", [name])
    if op.get_bind().dialect.name == "sqlite":
        for action in ("update", "delete"):
            op.execute(f"CREATE TRIGGER delivery_decision_{action}_immutable BEFORE {action} ON delivery_decision BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        op.execute("CREATE TRIGGER delivery_defect_source_immutable BEFORE UPDATE ON delivery_defect WHEN NEW.source != OLD.source OR NEW.source_sha256 != OLD.source_sha256 OR NEW.issue_id != OLD.issue_id OR NEW.project_id != OLD.project_id BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_PROVENANCE'); END")
        op.execute("CREATE TRIGGER delivery_defect_delete_immutable BEFORE DELETE ON delivery_defect BEGIN SELECT RAISE(ABORT, 'PROTECTED_HISTORY'); END")
        op.execute("CREATE TRIGGER defect_retest_binding_immutable BEFORE UPDATE ON defect_retest WHEN NEW.issue_id != OLD.issue_id OR NEW.project_id != OLD.project_id OR NEW.plan_id != OLD.plan_id OR NEW.case_version_id != OLD.case_version_id OR NEW.build_id != OLD.build_id OR NEW.binding_id != OLD.binding_id OR (OLD.flow_id IS NOT NULL AND (NEW.flow_id IS NULL OR NEW.flow_id != OLD.flow_id)) BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RETEST_BINDING'); END")
        op.execute("CREATE TRIGGER defect_retest_delete_immutable BEFORE DELETE ON defect_retest BEGIN SELECT RAISE(ABORT, 'PROTECTED_HISTORY'); END")
        # Existing Issue remains the projection. Integration updates must use the same
        # revisioned decision as human HTTP operations, even outside delivery UI.
        op.execute("CREATE TRIGGER issue_delivery_status_guard BEFORE UPDATE OF status ON issue WHEN NEW.status != OLD.status AND EXISTS (SELECT 1 FROM delivery_defect d WHERE d.issue_id=OLD.id AND NOT ((d.state='candidate' AND NEW.status='open') OR (d.state='confirmed' AND NEW.status='in_progress') OR (d.state='awaiting_retest' AND NEW.status='fixed') OR (d.state='closed' AND NEW.status='closed') OR (d.state='reopened' AND NEW.status='open'))) BEGIN SELECT RAISE(ABORT, 'DELIVERY_DEFECT_TRANSITION_REQUIRED'); END")
        op.execute("CREATE TRIGGER issue_delivery_delete_guard BEFORE DELETE ON issue WHEN EXISTS (SELECT 1 FROM delivery_defect WHERE issue_id=OLD.id) BEGIN SELECT RAISE(ABORT, 'PROTECTED_HISTORY'); END")
    else:
        op.execute("CREATE TRIGGER delivery_decision_immutable BEFORE UPDATE OR DELETE ON delivery_decision FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("E_STAGE_RESTORE_MATCHING_CHECKPOINT")

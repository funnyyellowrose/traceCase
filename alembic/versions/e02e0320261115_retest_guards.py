"""Complete immutable retest binding guards on already initialized E workspaces."""
from alembic import op

revision = "e02e0320261115"
down_revision = "e01e0320261115"
branch_labels = depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE TRIGGER IF NOT EXISTS defect_retest_binding_immutable BEFORE UPDATE ON defect_retest WHEN NEW.issue_id != OLD.issue_id OR NEW.project_id != OLD.project_id OR NEW.plan_id != OLD.plan_id OR NEW.case_version_id != OLD.case_version_id OR NEW.build_id != OLD.build_id OR NEW.binding_id != OLD.binding_id OR (OLD.flow_id IS NOT NULL AND (NEW.flow_id IS NULL OR NEW.flow_id != OLD.flow_id)) BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RETEST_BINDING'); END")
        op.execute("CREATE TRIGGER IF NOT EXISTS defect_retest_delete_immutable BEFORE DELETE ON defect_retest BEGIN SELECT RAISE(ABORT, 'PROTECTED_HISTORY'); END")


def downgrade():
    raise RuntimeError("E_STAGE_RESTORE_MATCHING_CHECKPOINT")

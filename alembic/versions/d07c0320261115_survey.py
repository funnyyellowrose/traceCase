"""C03 explicit survey grants and immutable page evidence."""
from alembic import op
import sqlalchemy as sa

revision = "d07c0320261115"
down_revision = "d06c0220261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("survey_grant",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("credentials", sa.Text()), sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.String(100), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_survey_grant_project_id", "survey_grant", ["project_id"])
    op.create_table("survey_capture",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("stage_id", sa.String(32), sa.ForeignKey("workflow_stage.id"), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("screenshot", sa.LargeBinary(), nullable=False),
        sa.Column("screenshot_sha256", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_survey_capture_stage_id", "survey_capture", ["stage_id"])
    if op.get_bind().dialect.name == "sqlite":
        for action in ("update", "delete"):
            op.execute(f"CREATE TRIGGER survey_capture_{action}_immutable BEFORE {action} ON survey_capture "
                       "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        op.execute("CREATE TRIGGER survey_grant_update_scope BEFORE UPDATE ON survey_grant "
                   "WHEN NEW.id IS NOT OLD.id OR NEW.project_id IS NOT OLD.project_id OR NEW.payload IS NOT OLD.payload "
                   "OR NEW.sha256 IS NOT OLD.sha256 OR NEW.credentials IS NOT OLD.credentials OR OLD.revoked=1 "
                   "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        op.execute("CREATE TRIGGER survey_grant_delete_immutable BEFORE DELETE ON survey_grant BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    else:
        op.execute("CREATE TRIGGER survey_capture_immutable BEFORE UPDATE OR DELETE ON survey_capture FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("C03_RESTORE_MATCHING_CHECKPOINT")

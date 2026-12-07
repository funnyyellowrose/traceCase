"""C01 immutable uploads/parses/publications and service targets in the shared outbox."""
from alembic import op
import sqlalchemy as sa

revision = "d05c0120261115"
down_revision = "d04b0620261115"
branch_labels = depends_on = None


def upgrade():
    op.create_table("material_upload",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False), sa.Column("title", sa.String(300), nullable=False),
        sa.Column("source", sa.LargeBinary(), nullable=False), sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("target_asset_id", sa.String(32), sa.ForeignKey("product_asset.id")),
        sa.Column("expected_revision", sa.Integer(), nullable=False), sa.Column("created_by", sa.String(100), nullable=False),
        sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_material_upload_project_id", "material_upload", ["project_id"])
    op.create_table("delivery_service_job",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("upload_id", sa.String(32), sa.ForeignKey("material_upload.id"), nullable=False),
        sa.Column("handler", sa.String(40), nullable=False), sa.Column("contract", sa.JSON(), nullable=False),
        sa.Column("contract_sha256", sa.String(64), nullable=False), sa.Column("state", sa.String(24), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False), sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("owner", sa.String(64)), sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(120)), sa.Column("result", sa.JSON()),
        sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("history", sa.JSON(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "upload_id", "state"):
        op.create_index("ix_delivery_service_job_" + name, "delivery_service_job", [name])
    op.create_table("material_parse",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("upload_id", sa.String(32), sa.ForeignKey("material_upload.id"), nullable=False),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("delivery_service_job.id"), nullable=False, unique=True),
        sa.Column("parser_version", sa.String(60), nullable=False), sa.Column("parser_sha256", sa.String(64), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_material_parse_upload_id", "material_parse", ["upload_id"])
    op.create_table("material_publication",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("parse_id", sa.String(32), sa.ForeignKey("material_parse.id"), nullable=False, unique=True),
        sa.Column("version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False, unique=True),
        sa.Column("actor", sa.String(100), nullable=False), sa.Column("acknowledged_warnings", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    with op.batch_alter_table("workflow_dispatch") as batch:
        batch.alter_column("stage_id", existing_type=sa.String(32), nullable=True)
        batch.add_column(sa.Column("service_id", sa.String(32), nullable=True))
        batch.create_foreign_key("fk_dispatch_service", "delivery_service_job", ["service_id"], ["id"])
        batch.create_index("ix_workflow_dispatch_service_id", ["service_id"])
        batch.create_unique_constraint("uq_dispatch_service_generation", ["service_id", "generation"])
        batch.create_check_constraint("dispatch_single_target", "(stage_id IS NOT NULL AND service_id IS NULL) OR (stage_id IS NULL AND service_id IS NOT NULL)")
    for table in ("material_upload", "material_parse", "material_publication"):
        if op.get_bind().dialect.name == "sqlite":
            for action in ("update", "delete"):
                op.execute(f"CREATE TRIGGER {table}_{action}_immutable BEFORE {action} ON {table} "
                           "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        elif op.get_bind().dialect.name == "postgresql":
            op.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
                       "FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("C01_RESTORE_MATCHING_CHECKPOINT_INSTEAD_OF_DELETING_SOURCE_HISTORY")

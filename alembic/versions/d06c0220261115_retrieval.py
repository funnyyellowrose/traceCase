"""C02 versioned retrieval indexes, immutable chunks and query provenance."""
from alembic import op
import sqlalchemy as sa

revision = "d06c0220261115"
down_revision = "d05c0120261115"
branch_labels = depends_on = None


def upgrade():
    with op.batch_alter_table("delivery_service_job") as batch:
        batch.alter_column("upload_id", existing_type=sa.String(32), nullable=True)
        batch.add_column(sa.Column("version_id", sa.String(32), nullable=True))
        batch.create_foreign_key("fk_service_version", "product_version", ["version_id"], ["id"])
        batch.create_index("ix_delivery_service_job_version_id", ["version_id"])
        batch.create_check_constraint("service_single_input", "(upload_id IS NOT NULL AND version_id IS NULL) OR (upload_id IS NULL AND version_id IS NOT NULL)")
    op.create_table("retrieval_index",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("version_id", sa.String(32), sa.ForeignKey("product_version.id"), nullable=False),
        sa.Column("specification", sa.JSON(), nullable=False), sa.Column("specification_sha256", sa.String(64), nullable=False),
        sa.Column("total_chunks", sa.Integer(), nullable=False), sa.Column("state", sa.String(24), nullable=False),
        sa.Column("manifest_sha256", sa.String(64)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("project_id", "version_id"):
        op.create_index("ix_retrieval_index_" + name, "retrieval_index", [name])
    op.create_table("retrieval_chunk",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("index_id", sa.String(32), sa.ForeignKey("retrieval_index.id"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False), sa.Column("embedding", sa.JSON(), nullable=False),
        sa.Column("embedding_sha256", sa.String(64), nullable=False), sa.UniqueConstraint("index_id", "ordinal"))
    op.create_index("ix_retrieval_chunk_index_id", "retrieval_chunk", ["index_id"])
    op.create_table("retrieval_head",
        sa.Column("version_id", sa.String(32), sa.ForeignKey("product_version.id"), primary_key=True),
        sa.Column("index_id", sa.String(32), sa.ForeignKey("retrieval_index.id"), nullable=False, unique=True),
        sa.Column("revision", sa.Integer(), nullable=False))
    op.create_table("retrieval_query",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_retrieval_query_project_id", "retrieval_query", ["project_id"])
    for table in ("retrieval_chunk", "retrieval_query"):
        if op.get_bind().dialect.name == "sqlite":
            for action in ("update", "delete"):
                op.execute(f"CREATE TRIGGER {table}_{action}_immutable BEFORE {action} ON {table} "
                           "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        else:
            op.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
                       "FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")
    if op.get_bind().dialect.name == "sqlite":
        for action in ("update", "delete"):
            op.execute(f"CREATE TRIGGER retrieval_index_{action}_ready BEFORE {action} ON retrieval_index "
                       "WHEN OLD.state='ready' BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        op.execute("CREATE TRIGGER retrieval_chunk_insert_ready BEFORE INSERT ON retrieval_chunk "
                   "WHEN (SELECT state FROM retrieval_index WHERE id=NEW.index_id)='ready' "
                   "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    else:
        op.execute("CREATE FUNCTION retrieval_guard() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                   "IF TG_TABLE_NAME='retrieval_index' THEN IF OLD.state='ready' THEN RAISE EXCEPTION 'IMMUTABLE_RECORD'; END IF; "
                   "IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW; END IF; "
                   "IF EXISTS(SELECT 1 FROM retrieval_index WHERE id=NEW.index_id AND state='ready') THEN "
                   "RAISE EXCEPTION 'IMMUTABLE_RECORD'; END IF; RETURN NEW; END $$")
        op.execute("CREATE TRIGGER retrieval_index_ready BEFORE UPDATE OR DELETE ON retrieval_index FOR EACH ROW EXECUTE FUNCTION retrieval_guard()")
        op.execute("CREATE TRIGGER retrieval_chunk_ready BEFORE INSERT ON retrieval_chunk FOR EACH ROW EXECUTE FUNCTION retrieval_guard()")


def downgrade():
    raise RuntimeError("C02_RESTORE_MATCHING_CHECKPOINT_INSTEAD_OF_DELETING_RETRIEVAL_HISTORY")

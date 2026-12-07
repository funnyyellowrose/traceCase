"""Delivery B01-B03: versioned assets, durable workflow, and ownership contracts."""
from alembic import op
import sqlalchemy as sa

revision = "d01b0320261115"
down_revision = "c07a20261112"
branch_labels = depends_on = None


def upgrade():
    def identity():
        return sa.Column("id", sa.String(32), primary_key=True)

    def created():
        return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)

    def field(name, kind, nullable=False):
        return sa.Column(name, kind, nullable=nullable)

    def foreign(name, target, nullable=False):
        return sa.Column(name, sa.String(32), sa.ForeignKey(target), nullable=nullable)

    op.create_table("product_asset", identity(),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        field("kind", sa.String(20)), field("revision", sa.Integer()),
        field("legacy_key", sa.String(120), True), created(), sa.UniqueConstraint("project_id", "legacy_key"))
    op.create_table("product_version", identity(), foreign("asset_id", "product_asset.id"),
        field("number", sa.Integer()), field("title", sa.String(300)), field("content", sa.JSON()),
        field("source", sa.LargeBinary(), True), field("sha256", sa.String(64)), field("origin", sa.String(32)),
        field("created_by", sa.String(100)), created(), sa.UniqueConstraint("asset_id", "number"))
    op.create_table("product_dependency",
        sa.Column("version_id", sa.String(32), sa.ForeignKey("product_version.id"), primary_key=True),
        sa.Column("source_version_id", sa.String(32), sa.ForeignKey("product_version.id"), primary_key=True))
    op.create_table("product_review", identity(), foreign("version_id", "product_version.id"),
        field("purpose", sa.String(30)), field("decision", sa.String(16)), field("actor", sa.String(100)),
        field("reason", sa.Text()), field("request_key", sa.String(100)), field("request_sha256", sa.String(64)),
        created(), sa.UniqueConstraint("request_key"))
    op.create_table("workflow_instance", identity(),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        field("name", sa.String(300)), field("input_versions", sa.JSON()), field("created_by", sa.String(100)),
        field("request_key", sa.String(100)), field("request_sha256", sa.String(64)), created(),
        sa.UniqueConstraint("request_key"))
    op.create_table("workflow_stage", identity(), foreign("workflow_id", "workflow_instance.id"),
        field("role", sa.String(24)), field("mode", sa.String(24)), field("state", sa.String(24)),
        field("revision", sa.Integer()), field("attempt", sa.Integer()), field("contract", sa.JSON()),
        field("contract_sha256", sa.String(64)), field("owner", sa.String(64), True),
        field("lease_expires_at", sa.DateTime(timezone=True), True), field("reason", sa.String(120), True),
        field("output", sa.JSON(), True), field("request_key", sa.String(100)),
        field("request_sha256", sa.String(64)), created(), field("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("request_key"))
    op.create_table("workflow_todo", identity(), foreign("stage_id", "workflow_stage.id"),
        field("kind", sa.String(30)), field("state", sa.String(20)), field("revision", sa.Integer()),
        field("question", sa.Text()), field("input_versions", sa.JSON()), field("impact_versions", sa.JSON()),
        field("candidates", sa.JSON()), field("answer", sa.JSON(), True), field("request_key", sa.String(100)),
        field("request_sha256", sa.String(64)), created(), sa.UniqueConstraint("request_key"))
    op.create_table("workflow_event", identity(), foreign("workflow_id", "workflow_instance.id"),
        foreign("stage_id", "workflow_stage.id", True), field("event", sa.String(40)),
        field("actor", sa.String(100)), field("data", sa.JSON()), created())
    op.create_table("workflow_action", identity(), foreign("stage_id", "workflow_stage.id"),
        field("attempt", sa.Integer()), field("action_key", sa.String(100)), field("state", sa.String(30)),
        field("intent", sa.JSON()), field("evidence", sa.JSON()), field("protected", sa.Boolean()),
        field("revision", sa.Integer()), created(), sa.UniqueConstraint("stage_id", "attempt", "action_key"))
    for name, fields in {
        "product_asset": ["project_id"], "product_version": ["asset_id"], "product_review": ["version_id"],
        "workflow_instance": ["project_id"], "workflow_stage": ["workflow_id", "state"],
        "workflow_todo": ["stage_id"], "workflow_event": ["workflow_id"], "workflow_action": ["stage_id"],
    }.items():
        for column in fields:
            op.create_index(f"ix_{name}_{column}", name, [column])
    immutable = ("product_version", "product_dependency", "product_review", "workflow_event")
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        for name in immutable:
            for operation in ("UPDATE", "DELETE"):
                op.execute(f"CREATE TRIGGER {name}_{operation.lower()}_immutable BEFORE {operation} ON {name} "
                           "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    elif dialect == "postgresql":
        op.execute("CREATE FUNCTION delivery_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ "
                   "BEGIN RAISE EXCEPTION 'IMMUTABLE_RECORD'; END; $$")
        for name in immutable:
            op.execute(f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON {name} "
                       "FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    for name in ("workflow_action", "workflow_event", "workflow_todo", "workflow_stage", "workflow_instance",
                 "product_review", "product_dependency", "product_version", "product_asset"):
        op.drop_table(name)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION delivery_immutable()")

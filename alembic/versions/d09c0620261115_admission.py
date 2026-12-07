"""C06 transactional change impacts and immutable execution manifests/checks."""
from alembic import op
import sqlalchemy as sa

revision = "d09c0620261115"
down_revision = "d08c0420261115"
branch_labels = depends_on = None


def upgrade():
    for table in ("change_impact", "execution_plan", "plan_check"):
        columns = [sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("payload", sa.JSON(), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)]
        if table == "plan_check":
            columns.append(sa.Column("plan_id", sa.String(32), sa.ForeignKey("execution_plan.id"), nullable=False))
        else:
            columns.append(sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False))
        if table == "execution_plan":
            columns.extend([sa.Column("request_key", sa.String(100), nullable=False, unique=True), sa.Column("fingerprint", sa.String(64), nullable=False)])
        op.create_table(table, *columns)
        name = "plan_id" if table == "plan_check" else "project_id"
        op.create_index(f"ix_{table}_{name}", table, [name])
        if op.get_bind().dialect.name == "sqlite":
            for action in ("update", "delete"):
                op.execute(f"CREATE TRIGGER {table}_{action}_immutable BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        else:
            op.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")


def downgrade():
    raise RuntimeError("C06_RESTORE_MATCHING_CHECKPOINT")

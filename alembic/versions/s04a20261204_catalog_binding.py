"""Order catalog fixtures belong to a namespace; concrete orders remain unique."""
from alembic import op
import sqlalchemy as sa

revision = "s04a20261204"
down_revision = "s03a20261201"
branch_labels = depends_on = None


def upgrade():
    table = "execution_binding"
    constraints = sa.inspect(op.get_bind()).get_unique_constraints(table)
    original = next(c for c in constraints if c["column_names"] == ["target_id", "object_id"])
    with op.batch_alter_table(table, naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"}) as batch:
        batch.drop_constraint(original["name"] or "uq_execution_binding_target_id", type_="unique")
    for name, keys, condition in (
        ("uq_execution_binding_object", ["target_id", "object_id"], "object_id <> 'catalog'"),
        ("uq_execution_binding_catalog", ["target_id", "namespace", "object_id"], "object_id = 'catalog'"),
    ):
        op.create_index(name, table, keys, unique=True, sqlite_where=sa.text(condition),
                        postgresql_where=sa.text(condition))


def downgrade():
    raise RuntimeError("RESTORE_MATCHING_BACKUP_FOR_GLOBAL_CATALOG_BINDINGS")

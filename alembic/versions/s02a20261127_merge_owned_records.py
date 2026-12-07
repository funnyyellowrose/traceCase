"""Merge six optional one-to-one records into their owners."""

from alembic import op
import sqlalchemy as sa

revision = "s02a20261127"
down_revision = "s01a20261127"
branch_labels = depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
MERGES = (
    ("parallel_review", "run_result", "result_id", (
        ("identity", "review_identity", sa.String(32)),
        ("status", "review_status", sa.String(20)),
        ("expires_at", "review_expires_at", TIMESTAMP),
        ("view", "review_view", sa.JSON()),
    )),
    ("fault_analysis", "run_result", "result_id", (
        ("revision", "fault_revision", sa.Integer()),
        ("version", "fault_version", sa.Integer()),
        ("checkpoint", "fault_checkpoint", sa.JSON()),
        ("view", "fault_view", sa.JSON()),
    )),
    ("run_memory", "run", "run_id", (
        ("case_id", "memory_case_id", sa.Integer()),
        ("selected", "memory_selected", sa.JSON()),
        ("applied", "memory_applied", sa.JSON()),
        ("checks", "memory_checks", sa.JSON()),
    )),
    ("execution_work", "workflow_stage", "id", (
        ("project_id", "work_project_id", sa.Integer(), "project.id"),
        ("plan_id", "work_plan_id", sa.String(32), "execution_plan.id"),
        ("case_version_id", "work_case_version_id", sa.String(32), "product_version.id"),
        ("descriptor", "work_descriptor", sa.JSON()),
        ("sha256", "work_sha256", sa.String(64)),
        ("result", "work_result", sa.JSON()),
        ("created_at", "work_created_at", TIMESTAMP),
    )),
    ("material_publication", "material_parse", "parse_id", (
        ("id", "publication_id", sa.String(32)),
        ("version_id", "publication_version_id", sa.String(32), "product_version.id"),
        ("actor", "publication_actor", sa.String(100)),
        ("acknowledged_warnings", "publication_warnings", sa.JSON()),
        ("created_at", "publication_created_at", TIMESTAMP),
    )),
    ("delivery_defect", "issue", "issue_id", (
        ("source", "defect_source", sa.JSON()),
        ("source_sha256", "defect_source_sha256", sa.String(64)),
        ("revision", "defect_revision", sa.Integer()),
        ("classification", "defect_classification", sa.String(24)),
        ("state", "defect_state", sa.String(24)),
        ("fixed_build", "defect_fixed_build", sa.String(200)),
    )),
)


def upgrade():
    bind = op.get_bind()
    sqlite = bind.dialect.name == "sqlite"
    if sqlite:
        op.execute("UPDATE run SET id = id WHERE 0")
    else:
        tables = sorted({name for source, parent, _, _ in MERGES for name in (source, parent)})
        op.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")

    invalid_defect = bind.scalar(sa.text(
        "SELECT 1 FROM delivery_defect d JOIN issue i ON i.id=d.issue_id WHERE i.project_id<>d.project_id LIMIT 1"
    ))
    if invalid_defect is not None:
        raise RuntimeError("DELIVERY_DEFECT_PROJECT_MISMATCH")

    if sqlite:
        for name in ("material_parse_update_immutable", "issue_delivery_status_guard", "issue_delivery_delete_guard"):
            op.execute(f"DROP TRIGGER {name}")
    else:
        op.execute("DROP TRIGGER material_parse_immutable ON material_parse")

    for source, parent, key, fields in MERGES:
        orphan = bind.scalar(sa.text(
            f"SELECT 1 FROM {source} s LEFT JOIN {parent} p ON p.id=s.{key} WHERE p.id IS NULL LIMIT 1"
        ))
        if orphan is not None:
            raise RuntimeError(f"ORPHANED_RECORDS_IN_{source.upper()}")
        for old, new, datatype, *reference in fields:
            ddl = f"ALTER TABLE {parent} ADD COLUMN {new} {datatype.compile(dialect=bind.dialect)}"
            if reference:
                table, column = reference[0].split(".")
                ddl += f" REFERENCES {table} ({column})"
            op.execute(ddl)
        old_columns = ", ".join(f's."{field[0]}"' for field in fields)
        new_columns = ", ".join(field[1] for field in fields)
        op.execute(f"UPDATE {parent} SET ({new_columns}) = ("
                   f"SELECT {old_columns} FROM {source} s WHERE s.{key}={parent}.id) "
                   f"WHERE id IN (SELECT {key} FROM {source})")
        op.drop_table(source)

    op.create_index("ix_workflow_stage_work_project_created", "workflow_stage", ["work_project_id", "work_created_at"])
    op.create_index("ix_workflow_stage_work_plan_id", "workflow_stage", ["work_plan_id"])
    op.create_index("uq_material_parse_publication_id", "material_parse", ["publication_id"], unique=True)
    op.create_index("uq_material_parse_publication_version_id", "material_parse", ["publication_version_id"], unique=True)
    protect_history(sqlite)


def protect_history(sqlite):
    parse_fields = ("id", "upload_id", "job_id", "parser_version", "parser_sha256", "source_sha256",
                    "payload", "sha256", "created_at")
    publication_fields = tuple(field[1] for field in MERGES[4][3])
    provenance_fields = ("id", "project_id", "defect_source", "defect_source_sha256")
    comparison = "IS NOT" if sqlite else "IS DISTINCT FROM"

    def changed(fields):
        return " OR ".join(f"CAST(NEW.{field} AS TEXT) {comparison} CAST(OLD.{field} AS TEXT)" for field in fields)

    publication_complete = " OR ".join(
        f"(NEW.publication_id IS NULL) <> (NEW.{field} IS NULL)" for field in publication_fields[1:]
    )
    parse_guard = (f"({changed(parse_fields)}) OR "
                   f"(OLD.publication_id IS NOT NULL AND ({changed(publication_fields)})) OR ({publication_complete})")
    provenance_guard = (f"OLD.defect_revision IS NOT NULL AND (NEW.defect_revision IS NULL OR "
                        f"({changed(provenance_fields)}))")
    expected_status = ("CASE NEW.defect_state WHEN 'candidate' THEN 'open' WHEN 'confirmed' THEN 'in_progress' "
                       "WHEN 'awaiting_retest' THEN 'fixed' WHEN 'closed' THEN 'closed' WHEN 'reopened' THEN 'open' END")
    status_guard = (f"OLD.defect_revision IS NOT NULL AND NEW.status {comparison} OLD.status AND "
                    f"NEW.status {comparison} ({expected_status})")
    if sqlite:
        for name, table, operation, condition, error in (
            ("material_parse_update_immutable", "material_parse", "UPDATE", parse_guard, "IMMUTABLE_RECORD"),
            ("material_parse_insert_publication_complete", "material_parse", "INSERT", publication_complete, "INCOMPLETE_PUBLICATION"),
            ("issue_delivery_source_guard", "issue", "UPDATE", provenance_guard, "IMMUTABLE_PROVENANCE"),
            ("issue_delivery_status_guard", "issue", "UPDATE", status_guard, "DELIVERY_DEFECT_TRANSITION_REQUIRED"),
            ("issue_delivery_delete_guard", "issue", "DELETE", "OLD.defect_revision IS NOT NULL", "PROTECTED_HISTORY"),
        ):
            op.execute(f"CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {condition} "
                       f"BEGIN SELECT RAISE(ABORT, '{error}'); END")
    else:
        op.execute(f"""
            CREATE FUNCTION guard_material_parse_history() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'IMMUTABLE_RECORD'; END IF;
                IF TG_OP = 'UPDATE' AND ({parse_guard}) THEN RAISE EXCEPTION 'IMMUTABLE_RECORD'; END IF;
                IF {publication_complete} THEN RAISE EXCEPTION 'INCOMPLETE_PUBLICATION'; END IF;
                RETURN NEW;
            END;
            $$
        """)
        op.execute("CREATE TRIGGER material_parse_immutable BEFORE INSERT OR UPDATE OR DELETE ON material_parse "
                   "FOR EACH ROW EXECUTE FUNCTION guard_material_parse_history()")
        op.execute(f"""
            CREATE FUNCTION guard_issue_delivery_history() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    IF OLD.defect_revision IS NOT NULL THEN RAISE EXCEPTION 'PROTECTED_HISTORY'; END IF;
                    RETURN OLD;
                END IF;
                IF {provenance_guard} THEN RAISE EXCEPTION 'IMMUTABLE_PROVENANCE'; END IF;
                IF {status_guard} THEN RAISE EXCEPTION 'DELIVERY_DEFECT_TRANSITION_REQUIRED'; END IF;
                RETURN NEW;
            END;
            $$
        """)
        op.execute("CREATE TRIGGER issue_delivery_history_guard BEFORE UPDATE OR DELETE ON issue "
                   "FOR EACH ROW EXECUTE FUNCTION guard_issue_delivery_history()")


def downgrade():
    raise RuntimeError("RESTORE_MATCHING_SCHEMA_CHECKPOINT")

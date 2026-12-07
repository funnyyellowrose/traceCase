"""Fold one-to-one coverage and response facts into their owning rows."""

from alembic import op
import sqlalchemy as sa

revision = "s01a20261127"
down_revision = "r01a20261116"
branch_labels = depends_on = None

RESPONSE_COLUMNS = ("response_id", "response_payload", "response_sha256", "response_created_at")


def upgrade():
    bind = op.get_bind()
    sqlite = bind.dialect.name == "sqlite"
    if sqlite:
        # Start a real SQLite write transaction before DDL in legacy driver mode.
        op.execute("UPDATE product_review SET id = id WHERE 0")
    else:
        op.execute("LOCK TABLE product_review, case_coverage_review, workflow_model_call, workflow_response "
                   "IN ACCESS EXCLUSIVE MODE")

    invalid_review = bind.scalar(sa.text("""
        SELECT coverage.review_id
        FROM case_coverage_review AS coverage
        LEFT JOIN product_review AS review ON review.id = coverage.review_id
        WHERE review.id IS NULL OR review.version_id <> coverage.case_version_id
        LIMIT 1
    """))
    orphan_response = bind.scalar(sa.text("""
        SELECT response.id
        FROM workflow_response AS response
        LEFT JOIN workflow_model_call AS call ON call.id = response.call_id
        WHERE call.id IS NULL
        LIMIT 1
    """))
    if invalid_review is not None or orphan_response is not None:
        raise RuntimeError("REVIEW_OR_RESPONSE_PARENT_MISMATCH")

    op.add_column("product_review", sa.Column("coverage_payload", sa.JSON(none_as_null=True)))
    op.execute("ALTER TABLE product_review ADD COLUMN coverage_sha256 VARCHAR(64) "
               "CONSTRAINT review_coverage_complete CHECK "
               "((coverage_payload IS NULL) = (coverage_sha256 IS NULL))")
    if sqlite:
        op.execute("DROP TRIGGER product_review_update_immutable")
    else:
        op.execute("DROP TRIGGER product_review_immutable ON product_review")
    op.execute("""
        UPDATE product_review
        SET (coverage_payload, coverage_sha256) = (
            SELECT payload, sha256 FROM case_coverage_review WHERE review_id = product_review.id
        )
        WHERE id IN (SELECT review_id FROM case_coverage_review)
    """)
    if sqlite:
        op.execute("CREATE TRIGGER product_review_update_immutable BEFORE UPDATE ON product_review "
                   "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
    else:
        op.execute("CREATE TRIGGER product_review_immutable BEFORE UPDATE OR DELETE ON product_review "
                   "FOR EACH ROW EXECUTE FUNCTION delivery_immutable()")
    op.create_index("ix_product_review_version_created_id", "product_review", ["version_id", "created_at", "id"])
    op.drop_index("ix_product_review_version_id", table_name="product_review")

    op.add_column("workflow_model_call", sa.Column("response_id", sa.String(32)))
    op.add_column("workflow_model_call", sa.Column("response_payload", sa.JSON(none_as_null=True)))
    op.add_column("workflow_model_call", sa.Column("response_sha256", sa.String(64)))
    date_type = sa.DateTime(timezone=True).compile(dialect=bind.dialect)
    op.execute(
        f"ALTER TABLE workflow_model_call ADD COLUMN response_created_at {date_type} "
        "CONSTRAINT model_call_response_complete CHECK ("
        "(response_id IS NULL) = (response_payload IS NULL) AND "
        "(response_id IS NULL) = (response_sha256 IS NULL) AND "
        "(response_id IS NULL) = (response_created_at IS NULL))"
    )
    op.execute("""
        UPDATE workflow_model_call
        SET (response_id, response_payload, response_sha256, response_created_at) = (
            SELECT id, payload, sha256, created_at FROM workflow_response WHERE call_id = workflow_model_call.id
        )
        WHERE id IN (SELECT call_id FROM workflow_response)
    """)
    op.create_index("uq_workflow_model_call_response_id", "workflow_model_call", ["response_id"], unique=True)
    predicate = sa.text("response_id IS NOT NULL")
    op.create_index("ix_workflow_model_call_stage_response", "workflow_model_call",
                    ["stage_id", "response_created_at", "response_id"],
                    sqlite_where=predicate, postgresql_where=predicate)
    guard_response(sqlite)

    op.drop_table("case_coverage_review")
    op.drop_table("workflow_response")


def guard_response(sqlite):
    if sqlite:
        changes = " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in RESPONSE_COLUMNS)
        fields = ", ".join(RESPONSE_COLUMNS)
        op.execute("CREATE TRIGGER workflow_model_call_response_update_immutable "
                   f"BEFORE UPDATE OF {fields} ON workflow_model_call "
                   f"WHEN OLD.response_id IS NOT NULL AND ({changes}) "
                   "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        op.execute("CREATE TRIGGER workflow_model_call_response_delete_immutable "
                   "BEFORE DELETE ON workflow_model_call WHEN OLD.response_id IS NOT NULL "
                   "BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_RECORD'); END")
        return

    op.execute("""
        CREATE FUNCTION guard_workflow_model_call_response() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'IMMUTABLE_RECORD';
            END IF;
            IF ROW(NEW.response_id, NEW.response_payload::text, NEW.response_sha256, NEW.response_created_at)
               IS DISTINCT FROM
               ROW(OLD.response_id, OLD.response_payload::text, OLD.response_sha256, OLD.response_created_at) THEN
                RAISE EXCEPTION 'IMMUTABLE_RECORD';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("CREATE TRIGGER workflow_model_call_response_update_immutable "
               "BEFORE UPDATE OF response_id, response_payload, response_sha256, response_created_at "
               "ON workflow_model_call FOR EACH ROW WHEN (OLD.response_id IS NOT NULL) "
               "EXECUTE FUNCTION guard_workflow_model_call_response()")
    op.execute("CREATE TRIGGER workflow_model_call_response_delete_immutable "
               "BEFORE DELETE ON workflow_model_call FOR EACH ROW WHEN (OLD.response_id IS NOT NULL) "
               "EXECUTE FUNCTION guard_workflow_model_call_response()")


def downgrade():
    raise RuntimeError("RESTORE_MATCHING_SCHEMA_CHECKPOINT")

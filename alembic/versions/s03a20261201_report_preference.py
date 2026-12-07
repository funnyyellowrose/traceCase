"""Authenticated report-language defaults per project environment."""

from alembic import op
import sqlalchemy as sa

revision = "s03a20261201"
down_revision = "s02a20261127"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "report_preference",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("app_user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "environment_id",
            sa.Integer(),
            sa.ForeignKey("environment.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("language", sa.String(8), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("report_preference")

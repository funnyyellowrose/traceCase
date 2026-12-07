"""C06 review and per-attempt memory application audit."""
from alembic import op
import sqlalchemy as sa

revision = "c06a20261112"
down_revision = "c05a20261112"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("project_memory", sa.Column("review_history", sa.JSON(), nullable=True))
    op.add_column("run_memory", sa.Column("checks", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("run_memory", "checks")
    op.drop_column("project_memory", "review_history")

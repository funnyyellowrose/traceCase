"""B08 endpoint-wide model HTTP request quotas."""
import sqlalchemy as sa
from alembic import op

revision = "b08a20261109"
down_revision = "b07a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("model_quota_pool", sa.Column("endpoint_id", sa.String(64), primary_key=True),
                    sa.Column("capacity", sa.Integer(), nullable=False),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("leases", sa.JSON(), nullable=False))


def downgrade():
    op.drop_table("model_quota_pool")

"""B07 owned account leases, shared by all execution and login capture paths."""
import sqlalchemy as sa
from alembic import op

revision = "b07a20261109"
down_revision = "b06a20261109"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("account_lease_pool", sa.Column("site", sa.String(64), primary_key=True),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("leases", sa.JSON(), nullable=False))


def downgrade():
    op.drop_table("account_lease_pool")

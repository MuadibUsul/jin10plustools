"""Disable legacy fixed brief schedule for every team."""
from alembic import op
import sqlalchemy as sa

revision = '0025'
down_revision = '0024'
branch_labels = None
depends_on = None


def upgrade():
    op.execute(sa.text('UPDATE brief_configs SET enabled = false WHERE enabled IS TRUE'))


def downgrade():
    # Fixed brief production remains manual-only after downgrading application code.
    pass

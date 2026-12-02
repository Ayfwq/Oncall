"""Record monitor recovery independently of manual closure."""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.add_column("incidents", sa.Column("signal_recovered_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("incidents", "signal_recovered_at")

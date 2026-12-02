"""Persist reviewed incident procedures."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0018"
down_revision = "0017"


def upgrade():
    op.create_table(
        "incident_procedures",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("signature", sa.String(64), nullable=False),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("sources", JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
    )
    op.create_index(
        "uq_incident_procedure_signature",
        "incident_procedures",
        ["project_id", "signature"],
        unique=True,
    )


def downgrade():
    op.drop_table("incident_procedures")

"""Version procedure memory and attribute successful SOP tool executions."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0020"
down_revision = "0019"


def upgrade():
    op.add_column(
        "incident_procedures",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "incident_procedures",
        sa.Column("review_note", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "incident_procedures",
        sa.Column("related_procedure_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_incident_procedure_related",
        "incident_procedures",
        "incident_procedures",
        ["related_procedure_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_table(
        "incident_procedure_revisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "procedure_id",
            sa.Uuid(),
            sa.ForeignKey("incident_procedures.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("sources", JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("procedure_id", "version", name="uq_procedure_revision_version"),
    )
    op.create_index(
        "ix_incident_procedure_revisions_procedure_id",
        "incident_procedure_revisions",
        ["procedure_id"],
    )
    op.add_column(
        "tool_runs",
        sa.Column("procedure_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_tool_runs_procedure_id_incident_procedures",
        "tool_runs",
        "incident_procedures",
        ["procedure_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_tool_runs_procedure_id", "tool_runs", ["procedure_id"])
    op.add_column("tool_runs", sa.Column("procedure_version", sa.Integer(), nullable=True))
    op.add_column("tool_runs", sa.Column("procedure_step_id", sa.String(40), nullable=True))

    bind = op.get_bind()
    existing = bind.execute(
        sa.text("SELECT id, body, sources, status FROM incident_procedures")
    ).mappings()
    table = sa.table(
        "incident_procedure_revisions",
        sa.column("id", sa.Uuid()),
        sa.column("procedure_id", sa.Uuid()),
        sa.column("version", sa.Integer()),
        sa.column("body", JSONB),
        sa.column("sources", JSONB),
        sa.column("status", sa.String(16)),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    snapshots = [
        {
            "id": uuid4(),
            "procedure_id": row["id"],
            "version": 1,
            "body": row["body"],
            "sources": row["sources"] or {},
            "status": row["status"],
            "created_at": datetime.now(UTC),
        }
        for row in existing
    ]
    if snapshots:
        bind.execute(table.insert(), snapshots)


def downgrade():
    op.drop_column("tool_runs", "procedure_step_id")
    op.drop_column("tool_runs", "procedure_version")
    op.drop_index("ix_tool_runs_procedure_id", table_name="tool_runs")
    op.drop_constraint("fk_tool_runs_procedure_id_incident_procedures", "tool_runs", type_="foreignkey")
    op.drop_column("tool_runs", "procedure_id")
    op.drop_index(
        "ix_incident_procedure_revisions_procedure_id",
        table_name="incident_procedure_revisions",
    )
    op.drop_table("incident_procedure_revisions")
    op.drop_constraint("fk_incident_procedure_related", "incident_procedures", type_="foreignkey")
    op.drop_column("incident_procedures", "related_procedure_id")
    op.drop_column("incident_procedures", "review_note")
    op.drop_column("incident_procedures", "version")

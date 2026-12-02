"""Add stable per-conversation message cursors for summaries and review jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.add_column(
        "conversations",
        sa.Column("last_message_seq", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("messages", sa.Column("sequence", sa.Integer(), nullable=True))

    # Deterministic migration order. New writes are serialized by locking their
    # Conversation row and incrementing last_message_seq.
    op.execute(
        """
        WITH numbered AS (
            SELECT id, conversation_id,
                   row_number() OVER (
                       PARTITION BY conversation_id ORDER BY created_at, id
                   ) AS seq
            FROM messages
        )
        UPDATE messages AS m SET sequence = numbered.seq
        FROM numbered WHERE numbered.id = m.id
        """
    )
    op.execute(
        """
        UPDATE conversations AS c
        SET last_message_seq = COALESCE((
            SELECT MAX(m.sequence) FROM messages AS m
            WHERE m.conversation_id = c.id
        ), 0)
        """
    )
    op.alter_column("messages", "sequence", nullable=False)
    op.create_unique_constraint(
        "uq_message_conversation_sequence", "messages", ["conversation_id", "sequence"]
    )
    op.add_column("conversation_summaries", sa.Column("through_seq", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE conversation_summaries AS s
        SET through_seq = m.sequence
        FROM messages AS m WHERE m.id = s.through_message_id
        """
    )


def downgrade():
    op.drop_column("conversation_summaries", "through_seq")
    op.drop_constraint("uq_message_conversation_sequence", "messages", type_="unique")
    op.drop_column("messages", "sequence")
    op.drop_column("conversations", "last_message_seq")

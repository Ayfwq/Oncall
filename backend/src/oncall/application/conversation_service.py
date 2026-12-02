from __future__ import annotations

import builtins
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.infrastructure.db.models import (
    BackgroundJob,
    Conversation,
    ConversationSummary,
    Message,
)


class ConversationService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        user_id: UUID,
        title: str = "新会话",
        project_id: UUID | None = None,
        incident_id: UUID | None = None,
        type_: str = "chat",
    ) -> Conversation:
        c = Conversation(
            user_id=user_id, title=title, project_id=project_id, incident_id=incident_id, type=type_
        )
        self.session.add(c)
        await self.session.commit()
        await self.session.refresh(c)
        return c

    async def list(
        self, user_id: UUID, include_archived: bool = False, query: str | None = None
    ) -> list[Conversation]:
        stmt = select(Conversation).where(
            Conversation.user_id == user_id, Conversation.type != "incident"
        )
        if not include_archived:
            stmt = stmt.where(Conversation.archived.is_(False))
        if query and query.strip():
            stmt = stmt.where(Conversation.title.ilike(f"%{query.strip()}%"))
        return list(
            (await self.session.scalars(stmt.order_by(Conversation.updated_at.desc()))).all()
        )

    async def get(self, conversation_id: UUID, user_id: UUID | None = None) -> Conversation | None:
        stmt = select(Conversation).where(Conversation.id == conversation_id)
        if user_id:
            stmt = stmt.where(Conversation.user_id == user_id)
        return await self.session.scalar(stmt)

    async def messages(self, conversation_id: UUID, limit: int = 500) -> builtins.list[Message]:
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence.desc())
            .limit(limit)
        )
        rows = list((await self.session.scalars(stmt)).all())
        rows.reverse()
        return rows

    async def recent_messages(
        self, conversation_id: UUID, limit: int = 30
    ) -> builtins.list[Message]:
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence.desc())
            .limit(limit)
        )
        rows = list((await self.session.scalars(stmt)).all())
        rows.reverse()
        return rows

    async def messages_after_summary(
        self, conversation_id: UUID, summary: ConversationSummary | None
    ) -> builtins.list[Message]:
        stmt = select(Message).where(Message.conversation_id == conversation_id)
        if summary and summary.through_seq is not None:
            stmt = stmt.where(Message.sequence > summary.through_seq)
        elif summary and summary.through_message_id:
            boundary = await self.session.get(Message, summary.through_message_id)
            if boundary:
                stmt = stmt.where(Message.sequence > boundary.sequence)
        stmt = stmt.order_by(Message.sequence.asc())
        return list((await self.session.scalars(stmt)).all())

    async def latest_summary(self, conversation_id: UUID) -> ConversationSummary | None:
        stmt = (
            select(ConversationSummary)
            .where(ConversationSummary.conversation_id == conversation_id)
            .order_by(ConversationSummary.created_at.desc(), ConversationSummary.id.desc())
            .limit(1)
        )
        return await self.session.scalar(stmt)

    async def add_message(
        self,
        conversation_id: UUID,
        role: str,
        content: str,
        channel: str = "web",
        metadata: dict | None = None,
        *,
        commit: bool = True,
        status: str = "completed",
        created_at: datetime | None = None,
    ) -> Message:
        # Locking the parent row gives every writer a stable monotonic cursor,
        # including concurrent notification, user, and Agent writes.
        c = await self.session.scalar(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if c is None:
            raise KeyError(conversation_id)
        c.last_message_seq += 1
        m = Message(
            conversation_id=conversation_id,
            role=role,
            content=content,
            channel=channel,
            status=status,
            metadata_json=metadata or {},
            sequence=c.last_message_seq,
            **({"created_at": created_at} if created_at is not None else {}),
        )
        self.session.add(m)
        c.updated_at = datetime.now().astimezone()
        if commit:
            await self.session.commit()
            await self.session.refresh(m)
        else:
            await self.session.flush()
        return m

    async def patch(
        self,
        conversation_id: UUID,
        user_id: UUID,
        title: str | None = None,
        archived: bool | None = None,
    ) -> Conversation | None:
        c = await self.get(conversation_id, user_id)
        if not c:
            return None
        if title is not None:
            c.title = title
        if archived is not None:
            if c.type == "ops" and archived:
                raise ValueError("运维主会话不能归档")
            c.archived = archived
        await self.session.commit()
        await self.session.refresh(c)
        return c

    async def delete(self, conversation_id: UUID, user_id: UUID, checkpointer=None) -> bool:
        c = await self.get(conversation_id, user_id)
        if not c:
            return False
        if c.type == "ops":
            raise ValueError("运维主会话不能删除")
        await self.session.execute(
            delete(BackgroundJob).where(
                BackgroundJob.payload["conversation_id"].astext == str(c.id)
            )
        )
        # LangGraph stores state by thread_id outside the conversations table,
        # so the SQL foreign-key cascades cannot remove it for us.
        if checkpointer is not None:
            await checkpointer.adelete_thread(str(c.id))
        await self.session.delete(c)
        await self.session.commit()
        return True

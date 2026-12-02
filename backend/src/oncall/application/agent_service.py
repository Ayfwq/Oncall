from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.agent.graph import OncallGraphRuntime
from oncall.agent.model_gateway import ModelProvider, ModelServiceError, get_model_provider
from oncall.agent.prompts import DECISION_SCHEMA, STREAM_ANSWER_PROMPT, SYSTEM_PROMPT
from oncall.agent.state import OncallState
from oncall.application.conversation_service import ConversationService
from oncall.application.long_term_memory import LongTermMemoryService, explicit_fact
from oncall.application.memory_policy import count_tokens, message_tokens
from oncall.bootstrap.config import get_settings
from oncall.domain.enums import AgentMode
from oncall.infrastructure.db.models import (
    AgentRun,
    Conversation,
    Incident,
    IncidentEvidence,
    Message,
    Project,
)
from oncall.jobs.queue import JobQueue

logger = logging.getLogger(__name__)


class AgentService:
    def __init__(
        self,
        session: AsyncSession,
        checkpointer=None,
        *,
        model: ModelProvider | None = None,
        runtime_factory: Callable[..., OncallGraphRuntime] = OncallGraphRuntime,
    ):
        self.session = session
        self.checkpointer = checkpointer
        self.model = model
        self.runtime_factory = runtime_factory

    async def run(
        self,
        conversation_id: UUID,
        user_message: str,
        channel: str = "web",
        mode: AgentMode | None = None,
        emit=None,
        incident_id_override: UUID | None = None,
        force_notification: bool = False,
        background_run_id: UUID | None = None,
        request_id: UUID | None = None,
        expected_generation: int | None = None,
    ) -> dict:
        conv = await self.session.get(Conversation, conversation_id)
        if not conv:
            raise KeyError(conversation_id)
        if conv.incident_id and incident_id_override and incident_id_override != conv.incident_id:
            raise KeyError(incident_id_override)
        incident_id = incident_id_override or conv.incident_id
        incident_project_id = conv.project_id
        if incident_id_override:
            incident = await self.session.get(Incident, incident_id_override)
            project = await self.session.get(Project, incident.project_id) if incident else None
            if not project or project.user_id != conv.user_id:
                raise KeyError(incident_id_override)
            incident_project_id = project.id
        if mode is None:
            mode = AgentMode.FOLLOW_UP if incident_id else AgentMode.CHAT
        existing_run = (
            await self.session.get(AgentRun, background_run_id) if background_run_id else None
        )
        if existing_run and existing_run.status == "completed":
            return {"run_id": str(existing_run.id)}
        followup_id = None
        content_hash = None
        if incident_id:
            incident = await self.session.scalar(
                select(Incident)
                .where(Incident.id == incident_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if expected_generation is not None and (
                not incident or incident.escalation_generation != expected_generation
            ):
                raise ValueError("告警代次已变化，请刷新后重试。")
            if request_id and mode is AgentMode.FOLLOW_UP:
                followup_id = uuid5(conversation_id, f"{incident_id}:{request_id}")
                content_hash = hashlib.sha256(user_message.encode()).hexdigest()
                existing = await self.session.get(AgentRun, followup_id)
                if existing:
                    if (existing.usage or {}).get("request_content_hash") != content_hash:
                        raise ValueError("请求编号已使用，且消息正文不同。")
                    if existing.status == "completed":
                        reply = await self.session.scalar(
                            select(Message.content)
                            .where(
                                Message.conversation_id == conversation_id,
                                Message.role == "assistant",
                                Message.metadata_json["agent_run_id"].astext == str(followup_id),
                            )
                            .limit(1)
                        )
                        return {"run_id": str(followup_id), "final_response": reply or ""}
                    raise ValueError("该请求已受理，请查看这次运行的状态；失败后可提交新请求。")
            if incident and incident.resolved_at:
                raise ValueError("该告警已经结案，历史对话仍可查看。")
            if mode is AgentMode.FOLLOW_UP:
                active_query = select(AgentRun.id).where(
                    AgentRun.incident_id == incident_id,
                    AgentRun.status == "running",
                )
                if background_run_id is not None:
                    active_query = active_query.where(AgentRun.id != background_run_id)
                active = await self.session.scalar(active_query.limit(1))
                if active:
                    raise ValueError("这次告警已有调查正在运行，请等它结束后再追问。")
            if incident and mode is AgentMode.INVESTIGATE:
                incident.status = "investigating"
        # Monitor-triggered investigation is an internal event, not a fake user turn.
        # Persist real Web/Feishu messages only; the resulting diagnosis is persisted
        # as the first visible assistant message in an Incident conversation.
        if not existing_run and not (channel == "monitor" and mode is AgentMode.INVESTIGATE):
            message = await ConversationService(self.session).add_message(
                conversation_id,
                "user",
                user_message,
                channel=channel,
                metadata={"incident_id": str(incident_id)} if incident_id else None,
                commit=not bool(incident_id),
            )
            fact = explicit_fact(user_message) if channel == "web" else None
            if (
                not incident_id
                and channel == "web"
                and user_message.lstrip().startswith(("记住", "请记住"))
            ):
                if fact:
                    saved = await LongTermMemoryService(self.session).remember(
                        conv.user_id,
                        fact,
                        project_id=conv.project_id
                        if any(x in fact for x in ("本项目", "这个项目"))
                        else None,
                        source_message_id=message.id,
                    )
                    reply = f"已保存长期记忆：{saved.content}"
                else:
                    reply = "这条记忆为空、过长或包含敏感凭据，未保存。请改写后重试。"
                await ConversationService(self.session).add_message(
                    conversation_id, "assistant", reply, channel=channel
                )
                return {"final_response": reply}
        run_id = background_run_id or followup_id
        run = existing_run or AgentRun(
            **({"id": run_id} if run_id else {}),
            mode=mode.value,
            conversation_id=conversation_id,
            incident_id=incident_id,
            status="running",
            model_profile="default",
            prompt_version="current",
            usage={"request_content_hash": content_hash} if content_hash else {},
        )
        run.status = "running"
        run.finished_at = None
        self.session.add(run)
        await self.session.commit()
        await self.session.refresh(run)
        initial: OncallState = {
            "run_id": str(run.id),
            "mode": mode.value,
            "channel": channel,
            "trigger": "alertmanager" if channel == "monitor" else channel,
            "trigger_id": str(background_run_id or run.id),
            "conversation_id": str(conversation_id),
            "incident_id": str(incident_id) if incident_id else None,
            "project_id": str(incident_project_id) if incident_project_id else None,
            "user_message": user_message,
            "called_tools": [],
            "evidence": [],
            "knowledge_refs": [],
            "force_notification": force_notification,
        }
        thread_id = (
            f"{conversation_id}:incident:{incident_id}"
            if conv.type == "ops" and incident_id
            else str(conversation_id)
        )
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}
        try:
            model = self.model or get_model_provider()
            runtime = self.runtime_factory(self.session, model=model, emit=emit)
            graph = runtime.build(self.checkpointer)
            result = await graph.ainvoke(initial, config=config)
            # Queue compaction durably. The model call happens in the worker,
            # after this answer has already been persisted and returned.
            try:
                model_context = runtime._context(result)
                context_tokens = (
                    count_tokens(json.dumps(model_context, ensure_ascii=False, default=str))
                    + max(
                        count_tokens(SYSTEM_PROMPT + DECISION_SCHEMA),
                        count_tokens(STREAM_ANSWER_PROMPT),
                    )
                    + message_tokens("assistant", result.get("final_response") or "")
                )
                if context_tokens >= get_settings().memory_compact_at_tokens:
                    await JobQueue(self.session).enqueue(
                        "memory_compact",
                        {"conversation_id": str(conversation_id)},
                        idempotency_key=f"memory-compact:{run.id}",
                        priority=200,
                    )
            except Exception:
                await self.session.rollback()
                logger.exception(
                    "conversation compaction enqueue failed",
                    extra={"conversation_id": str(conversation_id)},
                )
            if incident_id:
                incident = await self.session.get(Incident, incident_id)
                notice = "自动诊断失败：大模型服务异常。"
                if incident and notice in incident.summary:
                    incident.summary = (
                        incident.summary.replace("；" + notice, "").replace(notice, "").strip()
                    )
                    await self.session.commit()
            return result
        except Exception as exc:
            await self.session.rollback()
            try:
                failed_run = await self.session.get(AgentRun, run.id)
                if failed_run:
                    failed_run.status = "failed"
                    failed_run.finished_at = datetime.now().astimezone()
                if isinstance(exc, ModelServiceError):
                    await ConversationService(self.session).add_message(
                        conversation_id,
                        "assistant",
                        str(exc),
                        channel=channel,
                        status="failed",
                        commit=False,
                    )
                if isinstance(exc, ModelServiceError) and incident_id:
                    incident = await self.session.get(Incident, incident_id)
                    if incident and incident.status not in {"resolved", "failed"}:
                        notice = "自动诊断失败：大模型服务异常。"
                        if notice not in incident.summary:
                            incident.summary = f"{incident.summary.rstrip('；。')}；{notice}"
                        if incident.status == "investigating":
                            incident.status = "open"
                        self.session.add(
                            IncidentEvidence(
                                incident_id=incident.id,
                                type="model_service_error",
                                source="llm",
                                summary=str(exc),
                                data={"category": exc.category},
                            )
                        )
                await self.session.commit()
            except Exception:
                await self.session.rollback()
            raise

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from oncall.application.conversation_service import ConversationService
from oncall.application.incident_memory import select_incident_memory, select_profile
from oncall.application.long_term_memory import LongTermMemoryService
from oncall.application.memory_policy import take_recent_whole_turns
from oncall.bootstrap.config import get_settings
from oncall.infrastructure.db.models import (
    Conversation,
    Diagnosis,
    Incident,
    IncidentEvidence,
    Message,
    Project,
)
from oncall.infrastructure.db.session import SessionFactory


class ContextBuilder:
    def __init__(self, session: AsyncSession, session_factory: async_sessionmaker | None = None):
        self.session = session
        self.session_factory = session_factory or SessionFactory

    async def build(
        self,
        conversation_id: UUID,
        project_id: UUID | None,
        incident_id: UUID | None,
        *,
        channel: str = "web",
        user_message: str = "",
        mode: str = "chat",
    ) -> dict:
        msgs_pack, project, incident_pack, facts = await asyncio.gather(
            self._load_messages(conversation_id, incident_id),
            self._load_project(project_id),
            self._load_incident(incident_id),
            self._load_facts(conversation_id, project_id, channel, user_message),
        )
        msgs, summary = msgs_pack
        incident, evidence, latest_diag = incident_pack
        if incident and project:
            incident["project_name"] = project.get("name")
        memory = {}
        async with self.session_factory() as s:
            conversation = await s.get(Conversation, conversation_id)
            if conversation:
                if incident and project_id:
                    query = " ".join(
                        str(part)
                        for part in (
                            incident.get("anomaly_type"),
                            incident.get("summary"),
                            user_message,
                        )
                        if part
                    )
                    memory = await select_incident_memory(
                        s, conversation.user_id, project_id, query, report=mode == "investigate"
                    )
                else:
                    memory = {"preferences": select_profile(conversation.user_id, report=False)}
        return {
            "working_messages": [{"role": m.role, "content": m.content} for m in msgs],
            "conversation_summary": summary,
            "project_context": project,
            "incident_context": incident,
            "evidence": evidence,
            "previous_diagnosis": latest_diag,
            "long_term_facts": facts,
            "incident_memory": memory,
            "workspace_revision": 0,
            "goal": (
                "调查当前告警，基于现场证据说明影响、已确认原因和未解决项。"
                if mode == "investigate"
                else (user_message or "回答当前用户问题")[:500]
            ),
            "fault_window": (
                {
                    "start": (
                        datetime.fromisoformat(incident["first_seen"]) - timedelta(minutes=15)
                    ).isoformat(),
                    "end": incident.get("last_seen"),
                    "timezone": "UTC",
                }
                if incident
                else None
            ),
            "baseline_window": None,
            "focus": [
                str(value)
                for value in (
                    incident.get("anomaly_type") if incident else None,
                    incident.get("resource_key") if incident else None,
                )
                if value
            ],
            "constraints": [],
            "todos": [],
            "scratchpad": [
                {
                    "note_id": item.get("evidence_id"),
                    "kind": item.get("type", "tool_observation"),
                    "summary": item.get("summary", ""),
                    "evidence_ids": [item["evidence_id"]] if item.get("evidence_id") else [],
                    "status": "observed",
                }
                for item in evidence
            ],
            "decisions": [],
            "selected_memory_ids": [
                str(item.get("procedure_id"))
                for item in memory.get("procedures", [])
                if item.get("procedure_id")
            ]
            + [f"profile:{key}" for key in (memory.get("preferences") or {}) if key != "extensions"]
            + [f"profile:{key}" for key in (memory.get("preferences") or {}).get("extensions", {})]
            + [str(item.get("id")) for item in facts if item.get("id")],
            "selected_knowledge_refs": [],
        }

    async def _load_facts(
        self, conversation_id: UUID, project_id: UUID | None, channel: str, query: str
    ) -> list[dict]:
        if channel != "web":
            return []
        async with self.session_factory() as s:
            conv = await s.get(Conversation, conversation_id)
            if not conv:
                return []
            return await LongTermMemoryService(s).relevant(conv.user_id, project_id, query)

    async def _load_messages(self, conversation_id: UUID, incident_id: UUID | None):
        async with self.session_factory() as s:
            cs = ConversationService(s)
            conv = await s.get(Conversation, conversation_id)
            if conv and conv.type == "ops" and incident_id:
                stmt = (
                    select(Message)
                    .where(
                        Message.conversation_id == conversation_id,
                        Message.role.in_(["user", "assistant"]),
                        Message.metadata_json["incident_id"].astext == str(incident_id),
                    )
                    .order_by(Message.sequence.desc())
                    .limit(30)
                )
                rows = list((await s.scalars(stmt)).all())
                rows.reverse()
                return take_recent_whole_turns(rows, get_settings().memory_recent_tokens)[1], None
            summary = await cs.latest_summary(conversation_id)
            msgs = await cs.messages_after_summary(conversation_id, summary)
            return [
                m
                for m in msgs
                if m.role != "event"
                and not (conv and conv.type == "ops" and m.metadata_json.get("incident_id"))
            ], summary.summary if summary else None

    async def _load_project(self, project_id: UUID | None):
        if not project_id:
            return None
        async with self.session_factory() as s:
            p = await s.get(Project, project_id)
            return {"id": str(p.id), "name": p.name, "description": p.description} if p else None

    async def _load_incident(self, incident_id: UUID | None):
        if not incident_id:
            return None, [], None
        async with self.session_factory() as s:
            inc = await s.get(Incident, incident_id)
            if not inc:
                return None, [], None
            incident = {
                "id": str(inc.id),
                "status": inc.status,
                "severity": inc.severity,
                "anomaly_type": inc.anomaly_type,
                "resource_key": inc.resource_key,
                "summary": inc.summary,
                "first_seen": self._utc_iso(inc.first_seen),
                "last_seen": self._utc_iso(inc.last_seen),
                "project_name": None,
            }
            ev = list(
                (
                    await s.scalars(
                        select(IncidentEvidence)
                        .where(IncidentEvidence.incident_id == incident_id)
                        .order_by(IncidentEvidence.observed_at.desc(), IncidentEvidence.id.desc())
                        .limit(100)
                    )
                ).all()
            )
            ev.reverse()
            evidence = [
                {
                    "evidence_id": str(x.id),
                    "type": x.type,
                    "source_tool": x.source,
                    "observed_at": x.observed_at.isoformat() if x.observed_at else None,
                    "summary": x.summary,
                    "data": (x.data or {}).get("result")
                    if x.type == "tool_observation" and "ok" in (x.data or {})
                    else x.data,
                    "ok": (x.data or {}).get("ok") if x.type == "tool_observation" else None,
                    "error_code": (x.data or {}).get("error_code")
                    if x.type == "tool_observation"
                    else None,
                    "call_id": (x.data or {}).get("call_id")
                    if x.type == "tool_observation"
                    else None,
                    "truncated": bool((x.data or {}).get("truncated"))
                    if x.type == "tool_observation"
                    else False,
                    "source_ref": x.raw_ref,
                }
                for x in ev
            ]
            latest_diag = await s.scalar(
                select(Diagnosis)
                .where(Diagnosis.incident_id == incident_id)
                .order_by(Diagnosis.created_at.desc())
                .limit(1)
            )
            return incident, evidence, latest_diag.structured_json if latest_diag else None

    @staticmethod
    def _utc_iso(value):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.application.conversation_service import ConversationService
from oncall.application.ops_conversation import OpsConversationService
from oncall.bootstrap.config import get_settings
from oncall.infrastructure.db.models import (
    AgentRun,
    AlertmanagerAlert,
    BackgroundJob,
    Conversation,
    Incident,
    IncidentEvidence,
    Notification,
    Project,
)
from oncall.jobs.queue import JobQueue

SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}
SEVERITY_LABEL = {"info": "提示", "warning": "警告", "critical": "严重"}
BEIJING_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _parse_time(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _format_beijing_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(BEIJING_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def _value(value: object) -> float | None:
    if not isinstance(value, int | float | str) or isinstance(value, bool):
        return None
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _fingerprint(project_id: UUID, fingerprint: str) -> str:
    return hashlib.sha256(f"{project_id}|{fingerprint}".encode()).hexdigest()


def _group_key(payload: dict, labels: dict) -> str:
    explicit = str(payload.get("groupKey") or "").strip()
    if explicit:
        return explicit
    stable = {
        key: labels.get(key)
        for key in ("project_id", "alertname", "category")
        if labels.get(key) is not None
    }
    return repr(sorted(stable.items()))


def _notification_text(
    project_name: str,
    alert: dict,
    incident_id: UUID,
    fallback_at: datetime | None = None,
) -> str:
    labels = alert.get("labels") or {}
    annotations = alert.get("annotations") or {}
    severity = str(labels.get("severity") or "warning").lower()
    label = SEVERITY_LABEL.get(severity, severity)
    summary = annotations.get("summary") or labels.get("alertname") or "Prometheus 告警"
    description = annotations.get("description") or "Prometheus 检测到指标异常。"
    starts_at = _parse_time(alert.get("startsAt"))
    event_time = _format_beijing_time(starts_at or fallback_at)
    event_time_label = "发生时间" if starts_at else "系统记录时间"
    return "\n".join(
        [
            f"🚨 **{summary}**",
            "",
            f"**级别**：{label}",
            f"**项目**：{project_name}",
            *([f"**{event_time_label}**：{event_time}（北京时间）"] if event_time else []),
            f"**说明**：{description}",
            f"**告警名**：`{labels.get('alertname', 'unknown')}`",
            f"**当前值**：{alert.get('value', '暂无')}",
            f"**事件 ID**：`{incident_id}`",
            "",
            "Prometheus 已完成异常判断，接下来由大模型结合指标、日志和数据库信息进行诊断。",
        ]
    )


def _escalation_text(project_name: str, incident: Incident, stage: str) -> str:
    final = stage == "final_5h"
    title = "最后升级提醒" if final else "告警仍未恢复"
    action = (
        "这是本轮告警的最后一次自动推送，请立即处理。"
        if final
        else "系统将在后续升级时间点再次提醒。"
    )
    return "\n".join(
        [
            f"🚨 **{title}**",
            "",
            f"**级别**：{SEVERITY_LABEL.get(incident.severity, incident.severity)}",
            f"**项目**：{project_name}",
            f"**问题**：{incident.summary or incident.anomaly_type}",
            f"**事件 ID**：`{incident.id}`",
            f"**本轮发生次数**：{incident.occurrence_count}",
            "",
            "告警仍处于未恢复状态。",
            action,
        ]
    )


class IncidentService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def on_alertmanager_webhook(self, payload: dict) -> list[Incident]:
        """Consume Alertmanager events. No local metric/rule evaluation happens here."""
        now = datetime.now(UTC)
        alerts = [item for item in payload.get("alerts") or [] if isinstance(item, dict)]
        project_ids = set()
        for alert in alerts:
            labels = alert.get("labels")
            if isinstance(labels, dict):
                try:
                    project_ids.add(UUID(str(labels.get("project_id"))))
                except (TypeError, ValueError):
                    continue
        if not project_ids:
            return []
        projects = {
            str(project.id): project
            for project in (
                await self.session.scalars(
                    select(Project)
                    .where(Project.id.in_(project_ids))
                    .order_by(Project.id)
                    .with_for_update()
                )
            ).all()
        }
        incidents: dict[UUID, Incident] = {}
        source = get_settings().alertmanager_source_id
        for alert in alerts:
            labels = alert.get("labels")
            if not isinstance(labels, dict):
                continue
            project = projects.get(str(labels.get("project_id")))
            starts_at = _parse_time(alert.get("startsAt"))
            fingerprint = alert.get("fingerprint")
            status = alert.get("status", payload.get("status"))
            if (
                project is None
                or not starts_at
                or starts_at.utcoffset() is None
                or not isinstance(fingerprint, str)
                or not fingerprint.strip()
                or status not in ("firing", "resolved")
            ):
                continue
            key = _fingerprint(
                project.id, f"{source}|{fingerprint}|{starts_at.astimezone(UTC).isoformat()}"
            )
            stored = await self.session.scalar(
                select(AlertmanagerAlert).where(AlertmanagerAlert.fingerprint == key)
            )
            if stored and stored.status == "resolved" and status == "firing":
                continue
            annotations = alert.get("annotations") or {}
            if not isinstance(annotations, dict):
                annotations = {}
            severity = str(labels.get("severity", "warning")).lower()
            if severity not in SEVERITY_RANK:
                severity = "warning"
            name = str(labels.get("alertname") or "PrometheusAlert")[:160]
            if stored is None:
                stored = AlertmanagerAlert(
                    fingerprint=key, project_id=project.id, alertname=name, starts_at=starts_at
                )
                self.session.add(stored)
            stored.status = status
            stored.severity = severity
            stored.labels = labels
            stored.annotations = annotations
            stored.value = _value(alert.get("value"))
            stored.ends_at = _parse_time(alert.get("endsAt"))
            stored.received_at = now
            await self.session.flush()

            incident = await self.session.scalar(
                select(Incident).where(
                    Incident.project_id == project.id, Incident.fingerprint == key
                )
            )
            if status == "resolved":
                if incident and incident.signal_recovered_at is None:
                    incident.signal_recovered_at = stored.ends_at or now
                    await self._cancel_pending_escalations(incident.id)
                    incidents[incident.id] = incident
                continue
            if incident is None:
                incident = Incident(
                    project_id=project.id,
                    fingerprint=key,
                    status="open",
                    severity=severity,
                    anomaly_type=name,
                    resource_key=str(
                        labels.get("route")
                        or labels.get("instance")
                        or labels.get("service")
                        or "default"
                    )[:200],
                    summary=str(annotations.get("summary") or name),
                    first_seen=starts_at,
                    last_seen=now,
                    occurrence_count=1,
                    escalation_generation=1,
                )
                self.session.add(incident)
                await self.session.flush()
                conversation = Conversation(
                    user_id=project.user_id,
                    title=f"🚨 {name}",
                    project_id=project.id,
                    incident_id=incident.id,
                    type="incident",
                )
                self.session.add(conversation)
                await self.session.flush()
                await ConversationService(self.session).add_message(
                    conversation.id,
                    "event",
                    incident.summary,
                    channel="monitor",
                    metadata={"kind": "triggered", "incident_id": str(incident.id)},
                    commit=False,
                )
                self.session.add(
                    IncidentEvidence(
                        incident_id=incident.id,
                        type="alertmanager",
                        source="alertmanager",
                        summary=incident.summary,
                        data={
                            "alerts": [
                                {
                                    "fingerprint": fingerprint,
                                    "labels": labels,
                                    "annotations": annotations,
                                    "value": stored.value,
                                    "starts_at": starts_at.isoformat(),
                                }
                            ]
                        },
                    )
                )
                await self.session.flush()
                await self._schedule_escalations(incident, conversation, project.name, 1)
                await JobQueue(self.session).enqueue(
                    "incident_investigate",
                    {"incident_id": str(incident.id), "conversation_id": str(conversation.id)},
                    idempotency_key=f"incident_investigate:{incident.id}:cycle:1",
                    priority=20,
                    commit=False,
                )
            else:
                incident.last_seen = now
            incidents[incident.id] = incident
        await self.session.commit()
        return list(incidents.values())

    async def _schedule_escalations(
        self, incident: Incident, conversation: Conversation, project_name: str, generation: int
    ) -> None:
        settings = get_settings()
        plan = (
            (settings.incident_reminder_first_seconds, "reminder_2h"),
            (settings.incident_reminder_final_seconds, "final_5h"),
        )
        for delay_seconds, stage in plan:
            self.session.add(
                Notification(
                    incident_id=incident.id,
                    channel="feishu",
                    target="default",
                    available_at=datetime.now().astimezone() + timedelta(seconds=delay_seconds),
                    payload={
                        "kind": "escalated",
                        "stage": stage,
                        "incident_id": str(incident.id),
                        "conversation_id": str(conversation.id),
                        "severity": incident.severity,
                        "text": _escalation_text(project_name, incident, stage),
                    },
                    dedupe_key=f"incident:{incident.id}:escalated:{generation}:{stage}",
                )
            )

    async def _cancel_pending_escalations(self, incident_id: UUID) -> None:
        await self.session.execute(
            update(Notification)
            .where(
                Notification.incident_id == incident_id,
                Notification.channel == "feishu",
                Notification.status.in_(["pending", "sending"]),
                Notification.payload["kind"].astext == "escalated",
            )
            .values(status="suppressed", last_error="incident resolved before escalation")
        )

    async def _resolve_without_commit(self, incident: Incident, reason: str) -> None:
        if incident.status == "resolved" and incident.resolved_at is not None:
            return
        if incident.resolved_at is not None:
            incident.status = "resolved"
            await self._cancel_pending_escalations(incident.id)
            return
        incident.status = "resolved"
        incident.resolved_at = datetime.now().astimezone()
        incident.last_seen = incident.resolved_at
        await self._cancel_pending_escalations(incident.id)
        self.session.add(
            IncidentEvidence(
                incident_id=incident.id,
                type="incident_closed",
                source="operator" if reason == "manual_resolve" else reason,
                summary="告警调查已结案",
                data={"reason": reason},
            )
        )
        conversation_id = await self.session.scalar(
            select(Conversation.id)
            .where(Conversation.incident_id == incident.id)
            .order_by(Conversation.created_at, Conversation.id)
            .limit(1)
        )
        notice = Notification(
            incident_id=incident.id,
            channel="feishu",
            target="default",
            payload={
                "kind": "resolved",
                "incident_id": str(incident.id),
                "conversation_id": str(conversation_id) if conversation_id else None,
                "severity": "info",
                "summary": reason,
                "text": (
                    f"✅ **告警已结案**\n\n{incident.anomaly_type}\n结案原因：{reason}\n"
                    f"结案时间：{_format_beijing_time(incident.resolved_at)}（北京时间）"
                ),
            },
            dedupe_key=f"incident:{incident.id}:resolved",
        )
        self.session.add(notice)
        project = await self.session.get(Project, incident.project_id)
        if project:
            await OpsConversationService(self.session).record_notification(project.user_id, notice)

    async def enqueue_followup(
        self,
        incident_id: UUID,
        conversation_id: UUID,
        content: str,
        request_id: UUID,
        generation: int | None,
    ) -> BackgroundJob:
        incident = await self.session.scalar(
            select(Incident)
            .where(Incident.id == incident_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        conversation = await self.session.get(Conversation, conversation_id)
        if not incident or not conversation or conversation.incident_id != incident_id:
            raise ValueError("追问必须提交到该告警对应的对话窗口。")
        if generation is not None and generation != incident.escalation_generation:
            raise ValueError("告警代次已变化，请刷新后重试。")
        key = f"incident-follow-up:{incident_id}:{request_id}"
        prior = await self.session.scalar(
            select(BackgroundJob).where(BackgroundJob.idempotency_key == key)
        )
        if prior:
            if prior.payload.get("content") != content:
                raise ValueError("请求编号已使用，且消息正文不同。")
            await self.session.commit()
            return prior
        if incident.resolved_at:
            raise ValueError("该告警已经结案，历史对话仍可查看。")
        return await JobQueue(self.session).enqueue(
            "incident_follow_up",
            {
                "incident_id": str(incident_id),
                "conversation_id": str(conversation_id),
                "content": content,
                "generation": incident.escalation_generation,
            },
            idempotency_key=key,
            priority=50,
        )

    async def resolve(
        self, incident_id: UUID, reason: str = "manual_resolve", *, generation: int | None = None
    ) -> Incident | None:
        review_through_seq: int | None = None
        incident = await self.session.scalar(
            select(Incident)
            .where(Incident.id == incident_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not incident:
            return None
        if generation is not None and incident.escalation_generation != generation:
            raise ValueError("告警代次已变化，请刷新后重试。")
        if reason == "manual_resolve":
            conversation = await self.session.scalar(
                select(Conversation)
                .where(Conversation.incident_id == incident.id)
                .order_by(Conversation.created_at, Conversation.id)
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            conversation_id = conversation.id if conversation else None
            if (
                not conversation
                or not conversation_id
                or incident.status not in ("diagnosed", "resolved")
            ):
                raise ValueError("请等待首诊报告提交后再结案。")
            review_through_seq = conversation.last_message_seq
            if incident.resolved_at is None:
                running = await self.session.scalar(
                    select(AgentRun.id)
                    .where(AgentRun.incident_id == incident.id, AgentRun.status == "running")
                    .limit(1)
                )
                if running:
                    raise ValueError("请等待正在进行的调查结束后再结案。")
                queued = await self.session.scalar(
                    select(BackgroundJob.id)
                    .where(
                        BackgroundJob.type.in_(("incident_investigate", "incident_follow_up")),
                        BackgroundJob.status.in_(("pending", "running")),
                        BackgroundJob.payload["incident_id"].astext == str(incident.id),
                    )
                    .limit(1)
                )
                if queued:
                    raise ValueError("请等待已排队的调查完成后再结案。")
        await self._resolve_without_commit(incident, reason)
        if reason == "manual_resolve":
            resolved_at = incident.resolved_at
            if resolved_at is None:
                raise RuntimeError("incident resolution timestamp was not set")
            await JobQueue(self.session).enqueue(
                "incident_review",
                {
                    "incident_id": str(incident.id),
                    "conversation_id": str(conversation_id),
                    # Freeze the transcript before _resolve_without_commit appends
                    # its user-facing closure event to the same window.
                    "through_seq": review_through_seq,
                    "through_at": resolved_at.isoformat(),
                },
                idempotency_key=f"incident_review:{incident.id}",
                priority=100,
                commit=False,
            )
        await self.session.commit()
        return incident

    async def _delete_conversation_threads(
        self, incident_ids: list[UUID], checkpointer
    ) -> list[UUID]:
        conversation_ids = list(
            (
                await self.session.scalars(
                    select(Conversation.id).where(Conversation.incident_id.in_(incident_ids))
                )
            ).all()
        )
        if checkpointer is not None:
            for conversation_id in conversation_ids:
                await checkpointer.adelete_thread(str(conversation_id))
        return conversation_ids

    async def delete(self, incident_id: UUID, checkpointer=None) -> bool:
        incident = await self.session.get(Incident, incident_id)
        if not incident:
            return False
        conversation_ids = await self._delete_conversation_threads([incident_id], checkpointer)
        await self.session.execute(
            delete(BackgroundJob).where(
                or_(
                    BackgroundJob.payload["incident_id"].astext == str(incident_id),
                    BackgroundJob.payload["conversation_id"].astext.in_(
                        [str(item) for item in conversation_ids]
                    ),
                )
            )
        )
        await self.session.execute(
            delete(Conversation).where(Conversation.incident_id == incident_id)
        )
        await self.session.delete(incident)
        await self.session.commit()
        return True

    async def delete_many(self, incident_ids: list[UUID], checkpointer=None) -> int:
        """Delete a validated batch of incidents in one transaction."""
        ids = list(dict.fromkeys(incident_ids))
        if not ids:
            return 0
        conversation_ids = await self._delete_conversation_threads(ids, checkpointer)
        id_strings = [str(x) for x in ids]
        await self.session.execute(
            delete(BackgroundJob).where(
                or_(
                    BackgroundJob.payload["incident_id"].astext.in_(id_strings),
                    BackgroundJob.payload["conversation_id"].astext.in_(
                        [str(item) for item in conversation_ids]
                    ),
                )
            )
        )
        await self.session.execute(delete(Conversation).where(Conversation.incident_id.in_(ids)))
        result = cast(
            CursorResult[Any],
            await self.session.execute(delete(Incident).where(Incident.id.in_(ids))),
        )
        await self.session.commit()
        return int(result.rowcount or 0)

    async def add_evidence(
        self,
        incident_id: UUID,
        type_: str,
        source: str,
        summary: str,
        data: dict | None = None,
        raw_ref: str | None = None,
    ) -> IncidentEvidence:
        evidence = IncidentEvidence(
            incident_id=incident_id,
            type=type_,
            source=source,
            summary=summary,
            data=data or {},
            raw_ref=raw_ref,
        )
        self.session.add(evidence)
        await self.session.commit()
        await self.session.refresh(evidence)
        return evidence

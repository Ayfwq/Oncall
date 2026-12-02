from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.api.deps import current_user
from oncall.api.shared import _uuid, s
from oncall.application.conversation_service import ConversationService
from oncall.application.dtos import IncidentBatchDeleteDTO, IncidentResolveDTO
from oncall.application.project_service import ProjectService
from oncall.infrastructure.db.models import (
    AgentRun,
    BackgroundJob,
    Conversation,
    Diagnosis,
    Incident,
    IncidentEvidence,
    IncidentProcedure,
    IncidentProcedureRevision,
    Notification,
    Project,
    RetrievalTrace,
    ToolRun,
)
from oncall.infrastructure.db.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/incidents")
async def list_incidents(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    rows = list(
        (
            await db.scalars(
                select(Incident)
                .join(Project, Project.id == Incident.project_id)
                .where(Project.user_id == user.id)
                .order_by(Incident.last_seen.desc())
                .limit(200)
            )
        ).all()
    )
    return [
        {
            "id": str(x.id),
            "project_id": str(x.project_id),
            "status": x.status,
            "severity": x.severity,
            "summary": x.summary,
            "anomaly_type": x.anomaly_type,
            "resource_key": x.resource_key,
            "first_seen": x.first_seen,
            "last_seen": x.last_seen,
            "resolved_at": x.resolved_at,
            "signal_recovered_at": x.signal_recovered_at,
            "occurrence_count": x.occurrence_count,
        }
        for x in rows
    ]


@router.delete("/api/incidents")
async def delete_incidents(
    dto: IncidentBatchDeleteDTO,
    request: Request,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    ids = list(dict.fromkeys(dto.ids))
    owned_ids = set(
        (
            await db.scalars(
                select(Incident.id)
                .join(Project, Project.id == Incident.project_id)
                .where(Incident.id.in_(ids), Project.user_id == user.id)
            )
        ).all()
    )
    if len(owned_ids) != len(ids):
        raise HTTPException(404, "one or more incidents not found")
    from oncall.application.incident_service import IncidentService

    deleted = await IncidentService(db).delete_many(
        ids, getattr(request.app.state, "checkpointer", None)
    )
    return {"ok": True, "deleted": deleted}


@router.get("/api/incidents/{iid}")
async def incident_detail(
    iid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    x = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not x:
        raise HTTPException(404, "not found")
    d = await db.scalar(
        select(Diagnosis)
        .where(Diagnosis.incident_id == x.id)
        .order_by(Diagnosis.created_at.desc())
        .limit(1)
    )
    evidence = list(
        (
            await db.scalars(
                select(IncidentEvidence)
                .where(IncidentEvidence.incident_id == x.id)
                .order_by(IncidentEvidence.observed_at.asc())
                .limit(200)
            )
        ).all()
    )
    conv = await db.scalar(
        select(Conversation)
        .where(Conversation.incident_id == x.id)
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    review = (
        await db.scalar(
            select(BackgroundJob).where(BackgroundJob.idempotency_key == f"incident_review:{x.id}")
        )
        if x.resolved_at
        else None
    )
    return {
        "id": str(x.id),
        "project_id": str(x.project_id),
        "status": x.status,
        "severity": x.severity,
        "summary": x.summary,
        "anomaly_type": x.anomaly_type,
        "resource_key": x.resource_key,
        "first_seen": x.first_seen,
        "last_seen": x.last_seen,
        "resolved_at": x.resolved_at,
        "signal_recovered_at": x.signal_recovered_at,
        "occurrence_count": x.occurrence_count,
        "conversation_id": str(conv.id) if conv else None,
        "generation": x.escalation_generation,
        "review_status": review.status if review else None,
        "diagnosis": d.structured_json if d else None,
        "evidence": [
            {
                "id": str(e.id),
                "type": e.type,
                "source": e.source,
                "observed_at": e.observed_at,
                "summary": e.summary,
                "data": e.data,
                "raw_ref": e.raw_ref,
            }
            for e in evidence
        ],
    }


@router.delete("/api/incidents/{iid}")
async def delete_incident(
    iid: str,
    request: Request,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    from oncall.application.incident_service import IncidentService

    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    await IncidentService(db).delete(inc.id, getattr(request.app.state, "checkpointer", None))
    return {"ok": True}


@router.post("/api/incidents/{iid}/investigate")
async def reinvestigate(
    iid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    from uuid import uuid4

    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    if inc.resolved_at:
        raise HTTPException(409, "该告警已经结案")
    conv = await db.scalar(
        select(Conversation)
        .where(Conversation.incident_id == inc.id)
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    if not conv:
        conv = await ConversationService(db).create(
            user.id,
            title=f"🚨 {inc.anomaly_type}",
            project_id=inc.project_id,
            incident_id=inc.id,
            type_="incident",
        )
    from oncall.jobs.queue import JobQueue

    job = await JobQueue(db).enqueue(
        "incident_investigate",
        {"incident_id": str(inc.id), "conversation_id": str(conv.id), "manual": True},
        idempotency_key=f"incident_investigate:{inc.id}:manual:{uuid4()}",
        priority=10,
    )
    return {"job_id": str(job.id), "conversation_id": str(conv.id)}


@router.post("/api/incidents/{iid}/resolve")
async def manual_resolve(
    iid: str,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
    *,
    dto: IncidentResolveDTO | None = None,
):
    from oncall.application.incident_service import IncidentService

    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    try:
        await IncidentService(db).resolve(
            inc.id, "manual_resolve", generation=dto.generation if dto else None
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    review = await db.scalar(
        select(BackgroundJob).where(BackgroundJob.idempotency_key == f"incident_review:{inc.id}")
    )
    return {
        "ok": True,
        "status": "resolved",
        "generation": inc.escalation_generation,
        "review_job_id": str(review.id) if review else None,
        "review_status": review.status if review else None,
    }


@router.post("/api/incidents/{iid}/conversation")
async def incident_conversation(
    iid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    conv = await db.scalar(
        select(Conversation)
        .where(Conversation.incident_id == inc.id, Conversation.user_id == user.id)
        .order_by(Conversation.created_at.asc(), Conversation.id)
        .limit(1)
    )
    if not conv:
        raise HTTPException(404, "incident conversation not found")
    return {"conversation_id": str(conv.id), "generation": inc.escalation_generation}


@router.get("/api/projects/{pid}/incident-procedures")
async def list_incident_procedures(
    pid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    project_id = _uuid(pid)
    if not await ProjectService(db).get(project_id, user.id):
        raise HTTPException(404, "not found")
    rows = (
        await db.scalars(
            select(IncidentProcedure)
            .where(IncidentProcedure.project_id == project_id)
            .order_by(IncidentProcedure.id)
        )
    ).all()
    ids = [row.id for row in rows]
    usage: dict[tuple, int] = {}
    revisions: dict = {}
    index_statuses: dict[str, str] = {}
    if ids:
        usage_rows = (
            await db.execute(
                select(
                    ToolRun.procedure_id,
                    ToolRun.procedure_version,
                    func.count(func.distinct(AgentRun.incident_id)),
                )
                .join(AgentRun, AgentRun.id == ToolRun.agent_run_id)
                .where(
                    ToolRun.procedure_id.in_(ids),
                    ToolRun.status == "ok",
                    AgentRun.incident_id.is_not(None),
                )
                .group_by(ToolRun.procedure_id, ToolRun.procedure_version)
            )
        ).all()
        usage = {(row[0], row[1]): int(row[2]) for row in usage_rows}
        revision_rows = (
            await db.scalars(
                select(IncidentProcedureRevision)
                .where(IncidentProcedureRevision.procedure_id.in_(ids))
                .order_by(IncidentProcedureRevision.procedure_id, IncidentProcedureRevision.version)
            )
        ).all()
        for revision in revision_rows:
            revisions.setdefault(revision.procedure_id, []).append(
                {
                    "version": revision.version,
                    "status": revision.status,
                    "body": revision.body,
                    "sources": revision.sources,
                    "created_at": revision.created_at,
                    "usage_count": usage.get((revision.procedure_id, revision.version), 0),
                }
            )
        index_jobs = await db.execute(
            select(BackgroundJob.payload, BackgroundJob.status)
            .where(
                BackgroundJob.type == "procedure_index",
                BackgroundJob.payload["procedure_id"].astext.in_([str(key) for key in ids]),
            )
            .order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc())
        )
        for payload, status in index_jobs:
            index_statuses.setdefault(payload["procedure_id"], status)
    return [
        {
            "id": str(row.id),
            "version": row.version,
            "status": row.status,
            "index_status": index_statuses.get(str(row.id)),
            "published_version": next(
                (
                    item["version"]
                    for item in reversed(revisions.get(row.id, []))
                    if item["status"] == "published" and row.status != "withdrawn"
                ),
                None,
            ),
            "review_note": row.review_note,
            "related_procedure_id": str(row.related_procedure_id)
            if row.related_procedure_id
            else None,
            "usage_count": usage.get((row.id, row.version), 0),
            "body": row.body,
            "sources": row.sources,
            "versions": revisions.get(row.id, []),
        }
        for row in rows
    ]


@router.post("/api/projects/{pid}/incident-procedures/{procedure_id}/{action}")
async def review_incident_procedure(
    pid: str,
    procedure_id: str,
    action: str,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
    *,
    expected_version: int | None = None,
):
    project_id = _uuid(pid)
    if not await ProjectService(db).get(project_id, user.id):
        raise HTTPException(404, "not found")
    if action not in ("publish", "withdraw"):
        raise HTTPException(400, "invalid procedure action")
    row = await db.scalar(
        select(IncidentProcedure)
        .where(
            IncidentProcedure.project_id == project_id, IncidentProcedure.id == _uuid(procedure_id)
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(404, "not found")
    if expected_version is not None and expected_version != row.version:
        raise HTTPException(409, "程序记忆版本已变化，请刷新后重新审核。")
    from uuid import uuid4

    from oncall.jobs.queue import JobQueue

    row.status = "published" if action == "publish" else "withdrawn"
    if action == "publish":
        # This explicit maintainer action resolves an LLM-marked conflict draft.
        row.review_note = ""
    revision = await db.scalar(
        select(IncidentProcedureRevision).where(
            IncidentProcedureRevision.procedure_id == row.id,
            IncidentProcedureRevision.version == row.version,
        )
    )
    await db.execute(
        update(IncidentProcedureRevision)
        .where(
            IncidentProcedureRevision.procedure_id == row.id,
            IncidentProcedureRevision.status == "published",
            IncidentProcedureRevision.version != row.version,
        )
        .values(status="superseded" if action == "publish" else "withdrawn")
    )
    if revision:
        revision.status = row.status
    await JobQueue(db).enqueue(
        "procedure_index",
        {"procedure_id": str(row.id), "version": row.version},
        idempotency_key=f"procedure-index:{row.id}:{uuid4()}",
        priority=150,
        commit=False,
    )
    await db.commit()
    return {"id": str(row.id), "status": row.status}


@router.get("/api/incidents/{iid}/trace")
async def incident_trace(
    iid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    runs = list(
        (
            await db.scalars(
                select(AgentRun)
                .where(AgentRun.incident_id == inc.id)
                .order_by(AgentRun.started_at.desc())
                .limit(50)
            )
        ).all()
    )
    out = []
    for run in runs:
        tools = list(
            (
                await db.scalars(
                    select(ToolRun)
                    .where(ToolRun.agent_run_id == run.id)
                    .order_by(ToolRun.created_at.asc())
                )
            ).all()
        )
        retrievals = list(
            (
                await db.scalars(
                    select(RetrievalTrace)
                    .where(RetrievalTrace.agent_run_id == run.id)
                    .order_by(RetrievalTrace.created_at.asc())
                )
            ).all()
        )
        out.append(
            {
                "id": str(run.id),
                "mode": run.mode,
                "status": run.status,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
                "tools": [
                    {
                        "tool_name": x.tool_name,
                        "status": x.status,
                        "summary": x.summary,
                        "latency_ms": x.latency_ms,
                        "result_size": x.result_size,
                        "truncated": x.truncated,
                        "error_code": x.error_code,
                        "created_at": x.created_at,
                    }
                    for x in tools
                ],
                "retrievals": [
                    {
                        "query": x.query,
                        "hit_count": x.hit_count,
                        "refs": x.refs,
                        "latency_ms": x.latency_ms,
                        "status": x.status,
                        "error_code": x.error_code,
                        "created_at": x.created_at,
                    }
                    for x in retrievals
                ],
            }
        )
    notes = list(
        (
            await db.scalars(
                select(Notification)
                .where(Notification.incident_id == inc.id)
                .order_by(Notification.created_at.asc())
                .limit(100)
            )
        ).all()
    )
    return {
        "agent_runs": out,
        "notifications": [
            {
                "id": str(n.id),
                "status": n.status,
                "attempts": n.attempts,
                "last_error": n.last_error,
                "payload": n.payload,
                "created_at": n.created_at,
                "sent_at": n.sent_at,
            }
            for n in notes
        ],
    }


@router.post("/api/dev/incidents/trigger")
async def dev_trigger_incident(
    payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    if s.env.lower() != "development":
        raise HTTPException(404, "not found")
    from datetime import UTC, datetime
    from uuid import UUID, uuid4

    from oncall.application.incident_service import IncidentService

    try:
        pid = UUID(str(payload.get("project_id")))
    except (ValueError, TypeError):
        raise HTTPException(400, "invalid project_id")
    project = await ProjectService(db).get(pid, user.id)
    if not project:
        raise HTTPException(404, "project not found")
    metric_key = str(payload.get("metric_key") or "OncallDevelopmentAlert")
    value = float(payload.get("value", 1))
    severity = str(payload.get("severity") or "warning")
    fp = f"dev-{uuid4()}"
    created = await IncidentService(db).on_alertmanager_webhook(
        {
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "project_id": str(pid),
                        "alertname": metric_key,
                        "severity": severity,
                        "category": "development",
                    },
                    "annotations": {
                        "summary": str(payload.get("summary") or metric_key),
                        "description": "开发环境模拟的 Alertmanager 告警",
                    },
                    "value": str(value),
                    "fingerprint": fp,
                    "startsAt": datetime.now(UTC).isoformat(),
                }
            ],
        }
    )
    if not created:
        raise HTTPException(400, "unable to create development alert")
    inc = created[0]
    conv = await db.scalar(
        select(Conversation)
        .where(Conversation.incident_id == inc.id)
        .order_by(Conversation.created_at.asc())
        .limit(1)
    )
    return {
        "incident_id": str(inc.id),
        "conversation_id": str(conv.id) if conv else None,
        "status": inc.status,
    }


@router.post("/api/dev/incidents/{iid}/recover")
async def dev_recover_incident(
    iid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    if s.env.lower() != "development":
        raise HTTPException(404, "not found")
    from oncall.application.incident_service import IncidentService

    inc = await db.scalar(
        select(Incident)
        .join(Project, Project.id == Incident.project_id)
        .where(Incident.id == _uuid(iid), Project.user_id == user.id)
    )
    if not inc:
        raise HTTPException(404, "not found")
    await IncidentService(db).resolve(inc.id, "development_smoke_recovered")
    return {"ok": True, "status": "resolved"}

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.agent.model_gateway import get_model_provider
from oncall.api.deps import current_user
from oncall.api.shared import _uuid
from oncall.application.agent_service import AgentService
from oncall.application.conversation_service import ConversationService
from oncall.application.dtos import (
    ChatMessageDTO,
    ConversationCreateDTO,
    ConversationPatchDTO,
    MemoryFactCreateDTO,
)
from oncall.application.long_term_memory import LongTermMemoryService
from oncall.application.memory_service import ConversationMemoryService
from oncall.infrastructure.db.models import AgentRun, BackgroundJob, Incident, Message, Project
from oncall.infrastructure.db.session import SessionFactory, get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/conversations")
async def conversations(
    q: str | None = Query(default=None, max_length=200),
    include_archived: bool = False,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    rows = await ConversationService(db).list(user.id, include_archived=include_archived, query=q)
    return [
        {
            "id": str(x.id),
            "title": x.title,
            "type": x.type,
            "project_id": str(x.project_id) if x.project_id else None,
            "incident_id": str(x.incident_id) if x.incident_id else None,
            "archived": x.archived,
            "updated_at": x.updated_at,
        }
        for x in rows
    ]


@router.get("/api/memories")
async def list_memories(
    project_id: str | None = None,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    rows = await LongTermMemoryService(db).list(
        user.id, _uuid(project_id) if project_id else None, all_projects=project_id is None
    )
    return [
        {
            "id": str(row.id),
            "content": row.content,
            "project_id": str(row.project_id) if row.project_id else None,
            "source_message_id": str(row.source_message_id) if row.source_message_id else None,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.post("/api/memories")
async def create_memory(
    dto: MemoryFactCreateDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    if dto.project_id:
        project = await db.get(Project, dto.project_id)
        if not project or project.user_id != user.id:
            raise HTTPException(404, "project not found")
    try:
        row = await LongTermMemoryService(db).remember(
            user.id, dto.content, project_id=dto.project_id
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"id": str(row.id), "content": row.content}


@router.delete("/api/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    if not await LongTermMemoryService(db).forget(user.id, _uuid(memory_id)):
        raise HTTPException(404, "memory not found")
    return {"ok": True}


@router.post("/api/conversations")
async def create_conversation(
    dto: ConversationCreateDTO, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    c = await ConversationService(db).create(user.id, dto.title, dto.project_id)
    return {"id": str(c.id), "title": c.title}


@router.patch("/api/conversations/{cid}")
async def patch_conversation(
    cid: str,
    dto: ConversationPatchDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    try:
        c = await ConversationService(db).patch(_uuid(cid), user.id, dto.title, dto.archived)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not c:
        raise HTTPException(404, "not found")
    return {"id": str(c.id), "title": c.title, "archived": c.archived}


@router.delete("/api/conversations/{cid}")
async def delete_conversation(
    cid: str,
    request: Request,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    try:
        deleted = await ConversationService(db).delete(
            _uuid(cid), user.id, getattr(request.app.state, "checkpointer", None)
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "not found")
    return {"ok": True}


@router.get("/api/conversations/{cid}/messages")
async def list_messages(
    cid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    cid_u = _uuid(cid)
    if not await ConversationService(db).get(cid_u, user.id):
        raise HTTPException(404, "not found")
    rows = await ConversationService(db).messages(cid_u)
    return [
        {
            "id": str(x.id),
            "role": x.role,
            "content": x.content,
            "channel": x.channel,
            "created_at": x.created_at,
            "metadata": x.metadata_json,
        }
        for x in rows
    ]


@router.get("/api/conversations/{cid}/context-usage")
async def conversation_context_usage(
    cid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    cid_u = _uuid(cid)
    if not await ConversationService(db).get(cid_u, user.id):
        raise HTTPException(404, "not found")
    usage = await ConversationMemoryService(db, get_model_provider()).usage(cid_u)
    job = await db.scalar(
        select(BackgroundJob)
        .where(
            BackgroundJob.type == "memory_compact",
            BackgroundJob.status.in_(["pending", "running"]),
            BackgroundJob.payload.contains({"conversation_id": str(cid_u)}),
        )
        .order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc())
        .limit(1)
    )
    if not job:
        job = await db.scalar(
            select(BackgroundJob)
            .where(
                BackgroundJob.type == "memory_compact",
                BackgroundJob.payload.contains({"conversation_id": str(cid_u), "force": True}),
            )
            .order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc())
            .limit(1)
        )
    usage["compaction"] = (
        {"status": job.status, "error": job.last_error if job.status == "dead" else None}
        if job
        else None
    )
    return usage


@router.post("/api/conversations/{cid}/compact")
async def compact_conversation(
    cid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    from uuid import uuid4

    from oncall.jobs.queue import JobQueue

    cid_u = _uuid(cid)
    if not await ConversationService(db).get(cid_u, user.id):
        raise HTTPException(404, "not found")
    usage = await ConversationMemoryService(db, get_model_provider()).usage(cid_u)
    if not usage["can_compact"]:
        raise HTTPException(409, "目前没有可压缩的对话")
    active = await db.scalar(
        select(BackgroundJob)
        .where(
            BackgroundJob.type == "memory_compact",
            BackgroundJob.status.in_(["pending", "running"]),
            BackgroundJob.payload.contains({"conversation_id": str(cid_u)}),
        )
        .limit(1)
    )
    if active:
        return {"job_id": str(active.id), "status": active.status}
    job = await JobQueue(db).enqueue(
        "memory_compact",
        {"conversation_id": str(cid_u), "force": True},
        idempotency_key=f"manual-memory-compact:{cid_u}:{uuid4()}",
    )
    return {"job_id": str(job.id), "status": job.status}


@router.post("/api/conversations/{cid}/messages:stream")
async def chat(
    cid: str,
    dto: ChatMessageDTO,
    request: Request,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    cid_u = _uuid(cid)
    conv = await ConversationService(db).get(cid_u, user.id)
    if not conv:
        raise HTTPException(404, "not found")
    if conv.incident_id:
        from uuid import uuid4

        from oncall.application.incident_service import IncidentService

        if dto.incident_id and dto.incident_id != conv.incident_id:
            raise HTTPException(409, "当前窗口绑定到另一个告警。")
        try:
            job = await IncidentService(db).enqueue_followup(
                conv.incident_id, cid_u, dto.content, dto.request_id or uuid4(), dto.generation
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        run_id = job.id

        async def followup_events():
            def frame(event, payload):
                return f"event: {event}\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

            yield frame("status", {"stage": "queued", "run_id": str(run_id)})
            stop_at = asyncio.get_running_loop().time() + 300
            previous = None
            while asyncio.get_running_loop().time() < stop_at:
                async with SessionFactory() as agent_db:
                    current = await agent_db.get(BackgroundJob, run_id)
                    if not current or current.status == "dead":
                        yield frame(
                            "error",
                            {
                                "message": "追问未完成，请查看运行状态后重试。",
                                "run_id": str(run_id),
                            },
                        )
                        return
                    if current.status == "done":
                        answer = await agent_db.scalar(
                            select(Message.content)
                            .where(
                                Message.conversation_id == cid_u,
                                Message.role == "assistant",
                                Message.metadata_json["agent_run_id"].astext == str(run_id),
                            )
                            .order_by(Message.sequence.desc())
                            .limit(1)
                        )
                        if answer is None:
                            yield frame(
                                "error",
                                {
                                    "message": "运行结束，但没有已保存的答复。",
                                    "run_id": str(run_id),
                                },
                            )
                        else:
                            yield frame("final", {"content": answer, "run_id": str(run_id)})
                        return
                    if current.status != previous:
                        previous = current.status
                        yield frame("status", {"stage": previous, "run_id": str(run_id)})
                yield ": keepalive\n\n"
                await asyncio.sleep(1)
            yield frame(
                "error",
                {"message": "追问仍在处理，稍后可刷新此窗口读取答复。", "run_id": str(run_id)},
            )

        return StreamingResponse(
            followup_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    if dto.generation is not None:
        incident_id = conv.incident_id or dto.incident_id
        incident = await db.get(Incident, incident_id) if incident_id else None
        if not incident or incident.escalation_generation != dto.generation:
            raise HTTPException(409, "告警代次已变化，请刷新后重试。")
    checkpointer = getattr(request.app.state, "checkpointer", None)

    async def gen():
        import asyncio

        queue: asyncio.Queue = asyncio.Queue()

        def emit(event_type: str, data: dict) -> None:
            queue.put_nowait((event_type, data))

        async def work():
            try:
                # Streaming responses can outlive request-scoped dependencies. Give the
                # Agent its own DB session so persistence remains valid until the stream ends.
                async with SessionFactory() as agent_db:
                    state = await AgentService(agent_db, checkpointer).run(
                        cid_u,
                        dto.content,
                        dto.channel,
                        emit=emit,
                        incident_id_override=dto.incident_id,
                        request_id=dto.request_id,
                        expected_generation=dto.generation,
                    )
                text = (state or {}).get("final_response", "")
                queue.put_nowait(("final", {"content": text}))
            except Exception as e:
                queue.put_nowait(("error", {"message": str(e)}))

        tasks = getattr(request.app.state, "chat_tasks", None)
        if tasks is None:
            tasks = request.app.state.chat_tasks = set()
        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        yield (
            "event: status\ndata: "
            + json.dumps({"stage": "reasoning"}, ensure_ascii=False)
            + "\n\n"
        )
        while True:
            event_type, data = await queue.get()
            yield f"event: {event_type}\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"
            if event_type in ("final", "error"):
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/conversations/{cid}/runs/{run_id}")
async def read_conversation_run(
    cid: str, run_id: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    conversation_id, key = _uuid(cid), _uuid(run_id)
    if not await ConversationService(db).get(conversation_id, user.id):
        raise HTTPException(404, "not found")
    job = await db.get(BackgroundJob, key)
    run = await db.get(AgentRun, key)
    belongs = run is not None and run.conversation_id == conversation_id
    queued = (
        job is not None
        and job.type == "incident_follow_up"
        and (job.payload.get("conversation_id") == str(conversation_id))
    )
    if not belongs and not queued:
        raise HTTPException(404, "not found")
    run_usage = run.usage if belongs and run is not None else {}
    run_status = run.status if belongs and run is not None else None
    return {
        "run_id": str(key),
        "status": job.status if queued and job is not None else run_status,
        "stop_reason": (run_usage or {}).get("stop_reason"),
        "answer_status": (run_usage or {}).get("answer_status"),
    }

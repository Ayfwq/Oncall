from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from uuid import UUID

from oncall.agent.model_gateway import get_model_provider
from oncall.application.agent_service import AgentService
from oncall.application.incident_memory import learn_closed_incident, sync_procedure_index
from oncall.application.memory_service import ConversationMemoryService
from oncall.bootstrap.config import get_settings
from oncall.bootstrap.logging import configure_logging
from oncall.domain.enums import AgentMode
from oncall.infrastructure.db.session import SessionFactory
from oncall.jobs.queue import JobQueue

logger = logging.getLogger(__name__)


async def _renew_lease(job_id: UUID, attempt: int, seconds: int) -> None:
    while True:
        await asyncio.sleep(max(1, seconds // 3))
        try:
            async with SessionFactory() as db:
                if not await JobQueue(db).renew(job_id, attempt, seconds):
                    return
        except Exception:
            logger.warning("Could not renew Agent job lease: %s", job_id, exc_info=True)


async def loop() -> None:
    settings = get_settings()
    lease = max(settings.job_lease_seconds, settings.agent_run_timeout_seconds + 30)
    checkpointer_cm = None
    checkpointer = None
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        checkpointer_cm = AsyncPostgresSaver.from_conn_string(settings.langgraph_database_url)
        checkpointer = await checkpointer_cm.__aenter__()
        await checkpointer.setup()
    except Exception as exc:
        logger.exception("checkpointer unavailable: %s", exc)

    try:
        while True:
            did_work = False
            async with SessionFactory() as db:
                queue = JobQueue(db)
                job = await queue.claim(
                    [
                        "incident_investigate",
                        "incident_follow_up",
                        "incident_review",
                        "memory_compact",
                        "procedure_index",
                    ],
                    lease,
                )
                if job:
                    did_work = True
                    job_id = job.id
                    job_type, attempt = job.type, job.attempts
                    renewal = asyncio.create_task(_renew_lease(job_id, attempt, lease))
                    try:
                        if job.type == "memory_compact":
                            await ConversationMemoryService(
                                db, get_model_provider()
                            ).compact_if_needed(
                                UUID(job.payload["conversation_id"]),
                                force=bool(job.payload.get("force")),
                            )
                        elif job.type == "incident_review":
                            await learn_closed_incident(db, get_model_provider(), job.payload)
                        elif job.type == "procedure_index":
                            await sync_procedure_index(db, UUID(job.payload["procedure_id"]))
                        elif job.type == "incident_follow_up":
                            await AgentService(db, checkpointer).run(
                                UUID(job.payload["conversation_id"]),
                                job.payload["content"],
                                mode=AgentMode.FOLLOW_UP,
                                background_run_id=job_id,
                                expected_generation=job.payload["generation"],
                            )
                        else:
                            await AgentService(db, checkpointer).run(
                                UUID(job.payload["conversation_id"]),
                                "请基于当前 Incident 主动调查并生成完整故障报告。",
                                channel="monitor",
                                mode=AgentMode.INVESTIGATE,
                                force_notification=bool(job.payload.get("manual")),
                                background_run_id=job_id,
                            )
                        await queue.complete(job_id, attempt=attempt)
                        logger.info("background job completed type=%s job=%s", job_type, job_id)
                    except Exception as exc:
                        await db.rollback()
                        await queue.fail(job_id, str(exc), attempt=attempt)
                        logger.exception(
                            "background job failed type=%s job=%s: %s", job_type, job_id, exc
                        )
                    finally:
                        renewal.cancel()
                        with suppress(asyncio.CancelledError):
                            await renewal

                # The notification worker sends reports after the Agent commits them.

            if not did_work:
                await asyncio.sleep(settings.job_poll_seconds)
    finally:
        if checkpointer_cm:
            await checkpointer_cm.__aexit__(None, None, None)


def run() -> None:
    settings = get_settings()
    configure_logging(
        settings.log_level, settings.log_dir, settings.log_retention_days, "agent-worker"
    )
    asyncio.run(loop())

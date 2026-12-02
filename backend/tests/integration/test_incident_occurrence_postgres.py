import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from oncall.agent.context_builder import ContextBuilder
from oncall.agent.graph import OncallGraphRuntime
from oncall.agent.model_gateway import MockProvider
from oncall.api.main import (
    app,
    chat,
    list_incident_procedures,
    read_conversation_run,
    review_incident_procedure,
)
from oncall.application.conversation_service import ConversationService
from oncall.application.dtos import ChatMessageDTO
from oncall.application.incident_memory import (
    learn_closed_incident,
    read_profile,
    sync_procedure_index,
)
from oncall.application.incident_service import IncidentService
from oncall.infrastructure.db.models import (
    AgentRun,
    BackgroundJob,
    Conversation,
    IncidentEvidence,
    IncidentProcedure,
    IncidentProcedureRevision,
    Message,
    Notification,
    Project,
    ToolRun,
    User,
)
from oncall.infrastructure.db.session import SessionFactory
from oncall.jobs.queue import JobQueue
from sqlalchemy import String, delete, select
from sqlalchemy.exc import OperationalError
from starlette.requests import Request


@pytest.mark.integration
async def test_concurrent_alert_delivery_and_late_recovery(service_gate, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "oncall.application.incident_memory._profile_path",
        lambda user_id: tmp_path / f"{user_id}.json",
    )
    async with SessionFactory() as db:
        try:
            await db.execute(select(1))
        except (OSError, OperationalError):
            service_gate(False, "PostgreSQL unavailable for alert occurrence test")
        owner = User(username=f"incident-test-{uuid4()}")
        db.add(owner)
        await db.flush()
        project = Project(user_id=owner.id, name="Occurrence test")
        db.add(project)
        await db.commit()

        start = datetime.now(UTC) - timedelta(minutes=10)
        orders = {
            "status": "firing",
            "fingerprint": "orders",
            "startsAt": start.isoformat(),
            "labels": {"project_id": str(project.id), "alertname": "Latency", "route": "/orders"},
        }
        payments = {
            **orders,
            "fingerprint": "payments",
            "labels": {**orders["labels"], "route": "/pay"},
        }

        async def deliver(*alerts):
            async with SessionFactory() as delivery_db:
                return await IncidentService(delivery_db).on_alertmanager_webhook(
                    {"groupKey": "same group", "alerts": list(alerts)}
                )

        try:
            first, duplicate = await asyncio.gather(deliver(orders), deliver(orders))
            assert first[0].id == duplicate[0].id
            original = first[0].id
            together = await deliver(orders, payments)
            assert len(together) == 2

            resolved = {**orders, "status": "resolved"}
            (recovered,) = await deliver(resolved)
            assert recovered.signal_recovered_at
            assert recovered.resolved_at is None
            (renewed,) = await deliver({**orders, "startsAt": datetime.now(UTC).isoformat()})
            assert renewed.id != original
            assert await deliver(orders) == []
            assert await deliver(resolved) == []

            ids = {row.id for row in together} | {renewed.id}
            windows = (
                await db.scalars(select(Conversation).where(Conversation.incident_id.in_(ids)))
            ).all()
            assert len(windows) == 3
            assert {window.incident_id for window in windows} == ids
            window = next(window for window in windows if window.incident_id == original)
            report = AgentRun(
                conversation_id=window.id,
                incident_id=original,
                mode="investigate",
                status="running",
            )
            db.add(report)
            await db.commit()
            state = {
                "run_id": str(report.id),
                "conversation_id": str(window.id),
                "incident_id": str(original),
                "mode": "investigate",
                "final_response": "订单延迟，根因待查",
                "diagnosis": {"summary": "订单延迟", "root_cause": "待查", "confidence": 0},
                "stop_reason": "tool_budget",
            }
            graph = OncallGraphRuntime(db, model=MockProvider())
            await graph.persist_result(state)
            await graph.persist_result(state)
            messages = (
                await db.scalars(select(Message).where(Message.conversation_id == window.id))
            ).all()
            assert sorted(item.role for item in messages) == ["assistant", "event"]
            notice = await db.scalar(
                select(Notification).where(
                    Notification.dedupe_key == f"incident:{original}:diagnosis:{report.id}"
                )
            )
            assert notice.payload["conversation_id"] == str(window.id)
            assert report.usage["stop_reason"] == "tool_budget"
            jobs = (
                await db.scalars(
                    select(BackgroundJob).where(
                        BackgroundJob.payload["incident_id"].astext.in_([str(item) for item in ids])
                    )
                )
            ).all()
            assert len(jobs) == 3
            job = next(job for job in jobs if job.payload["incident_id"] == str(original))
            job.status = "done"
            preference = await ConversationService(db).add_message(
                window.id,
                "user",
                "以后诊断报告请用英文。",
                channel="web",
                commit=False,
            )
            evidence = IncidentEvidence(
                incident_id=original,
                type="tool_observation",
                source="search_logs",
                summary="req-91 upstream 1800ms",
            )
            db.add_all([preference, evidence])
            await db.commit()
            service = IncidentService(db)
            key = uuid4()
            follow_up = await service.enqueue_followup(original, window.id, "追问一", key, 1)
            same = await service.enqueue_followup(original, window.id, "追问一", key, 1)
            assert follow_up.id == same.id
            response = await chat(
                str(window.id),
                ChatMessageDTO(content="追问一", request_id=key, generation=1),
                Request({"type": "http", "app": app}),
                owner,
                db,
            )
            events = response.body_iterator
            assert str(follow_up.id) in await anext(events)
            await events.aclose()
            assert (await read_conversation_run(str(window.id), str(follow_up.id), owner, db))[
                "status"
            ] == "pending"
            async with SessionFactory() as validation_db:
                with pytest.raises(ValueError, match="正文不同"):
                    await IncidentService(validation_db).enqueue_followup(
                        original, window.id, "不同内容", key, 1
                    )
            later = await service.enqueue_followup(original, window.id, "追问二", uuid4(), 1)
            async with SessionFactory() as validation_db:
                with pytest.raises(ValueError, match="已排队"):
                    await IncidentService(validation_db).resolve(original)
            async with SessionFactory() as queue_db, SessionFactory() as concurrent_db:
                queue = JobQueue(queue_db)
                first = await queue.claim(["incident_follow_up"])
                assert first.id == follow_up.id
                assert await JobQueue(concurrent_db).claim(["incident_follow_up"]) is None
                await queue.complete(first.id)
                second = await queue.claim(["incident_follow_up"])
                assert second.id == later.id
                await queue.complete(second.id)
            await service.resolve(original)
            await service.resolve(original)
            late_message = await ConversationService(db).add_message(
                window.id,
                "assistant",
                "不应进入已经冻结的复盘快照",
                channel="agent",
                commit=False,
            )
            await db.commit()
            reviews = (
                await db.scalars(
                    select(BackgroundJob).where(
                        BackgroundJob.idempotency_key == f"incident_review:{original}"
                    )
                )
            ).all()
            (review,) = reviews
            assert review.payload["through_seq"] == preference.sequence

            class ReviewModel(MockProvider):
                async def extract_incident_memory(self, messages):
                    ids = {item["id"] for item in messages}
                    assert str(evidence.id) in ids and str(preference.id) in ids
                    assert str(late_message.id) not in ids
                    return {
                        "profile_changes": [
                            {
                                "key": "report_language",
                                "value": "en",
                                "source_message_id": str(preference.id),
                                "quote": preference.content,
                            },
                            {
                                "key": "chat_language",
                                "value": "en",
                                "source_message_id": str(evidence.id),
                                "quote": evidence.summary,
                            },
                        ],
                        "procedures": [
                            {
                                "title": "Check upstream",
                                "goal": "Latency",
                                "trigger": "Latency",
                                "preconditions": [],
                                "steps": [
                                    {
                                        "action": "Read request timing",
                                        "tool": "search_logs",
                                        "expected": "Upstream timing",
                                        "evidence_ids": [str(evidence.id)],
                                    }
                                ],
                                "success_signals": ["Timed request"],
                                "stop_conditions": ["No request ID"],
                            },
                        ],
                    }

            await learn_closed_incident(db, ReviewModel(), review.payload)
            await learn_closed_incident(db, ReviewModel(), review.payload)
            profile = read_profile(owner.id)
            assert profile["revision"] == 1
            assert set(profile["preferences"]) == {"report_language"}
            (candidate,) = (
                await db.scalars(
                    select(IncidentProcedure).where(IncidentProcedure.project_id == project.id)
                )
            ).all()
            assert candidate.status == "draft" and len(candidate.sources) == 1
            assert candidate.version == 1
            assert await db.scalar(
                select(IncidentProcedureRevision.id).where(
                    IncidentProcedureRevision.procedure_id == candidate.id,
                    IncidentProcedureRevision.version == 1,
                )
            )

            # Publish/index v1 so the next write must search Milvus candidates,
            # then verify that PostgreSQL still authorizes the returned version.
            candidate_index_rows = {}
            candidate_searches = []

            class CandidateIndex:
                async def upsert(self, rows):
                    candidate_index_rows.update({row["id"]: row for row in rows})

                async def delete_document(self, key):
                    for row_id in [
                        row_id
                        for row_id, value in candidate_index_rows.items()
                        if value["document_id"] == key
                    ]:
                        candidate_index_rows.pop(row_id, None)

                async def dense_search(self, vector, limit=8, *, project_scope=None):
                    candidate_searches.append((vector, project_scope))
                    return [
                        {
                            "document_id": row["document_id"],
                            "version_id": row["version_id"],
                            "score": 0.9,
                        }
                        for row in candidate_index_rows.values()
                        if row["project_scope"] == project_scope
                    ][:limit]

            async def embed_candidate(_texts):
                return [[1.0]]

            monkeypatch.setattr(
                "oncall.application.incident_memory.MilvusKnowledgeIndex",
                lambda _name: CandidateIndex(),
            )
            monkeypatch.setattr(
                "oncall.application.incident_memory.get_embedding_provider",
                lambda: SimpleNamespace(embed=embed_candidate),
            )
            monkeypatch.setattr(
                "oncall.application.incident_memory.get_settings",
                lambda: SimpleNamespace(embedding_api_key="test", memory_facts_tokens=1000),
            )
            await review_incident_procedure(
                str(project.id), str(candidate.id), "publish", owner, db
            )
            await sync_procedure_index(db, candidate.id)
            assert f"{candidate.id}:v1" in candidate_index_rows

            class RevisedReviewModel(ReviewModel):
                async def extract_incident_memory(self, messages):
                    return {
                        "profile_changes": [],
                        "procedures": [
                            {
                                "title": "Check upstream request timing",
                                "goal": "Investigate API request delay",
                                "trigger": "Latency API route",
                                "preconditions": ["Request ID is available"],
                                "steps": [
                                    {
                                        "action": "Read the correlated request timing",
                                        "tool": "search_logs",
                                        "expected": "Request timing includes upstream duration",
                                        "evidence_ids": [str(evidence.id)],
                                    }
                                ],
                                "success_signals": ["Correlated request timing"],
                                "stop_conditions": ["No request ID in covered logs"],
                            }
                        ],
                    }

                async def compare_incident_procedures(self, candidate_body, previous):
                    return {
                        "action": "revise",
                        "procedure_id": previous[0]["procedure_id"],
                        "base_version": previous[0]["procedure_version"],
                    }

            await learn_closed_incident(db, RevisedReviewModel(), review.payload)
            assert candidate_searches and candidate_searches[-1][1] == str(project.id)
            await db.refresh(candidate)
            assert candidate.version == 2 and candidate.status == "draft"
            assert sorted(
                (
                    await db.scalars(
                        select(IncidentProcedureRevision.version).where(
                            IncidentProcedureRevision.procedure_id == candidate.id
                        )
                    )
                ).all()
            ) == [1, 2]
            next_window = next(item for item in windows if item.incident_id == renewed.id)
            builder = ContextBuilder(db)
            before = await builder.build(next_window.id, project.id, renewed.id, mode="investigate")
            assert before["incident_memory"]["preferences"] == {"report_language": "en"}
            assert [
                item["procedure_version"] for item in before["incident_memory"]["procedures"]
            ] == [1]
            catalog = await list_incident_procedures(str(project.id), owner, db)
            assert catalog[0]["published_version"] == 1
            await review_incident_procedure(
                str(project.id), str(candidate.id), "publish", owner, db
            )
            index_job = await db.scalar(
                select(BackgroundJob).where(
                    BackgroundJob.type == "procedure_index",
                    BackgroundJob.payload["procedure_id"].astext == str(candidate.id),
                )
            )
            assert index_job is not None
            indexed = {}

            class Index:
                async def upsert(self, rows):
                    indexed.update({row["id"]: row for row in rows})

                async def delete_document(self, key):
                    for row_id in [
                        row_id for row_id, value in indexed.items() if value["document_id"] == key
                    ]:
                        indexed.pop(row_id, None)

            async def embed(_texts):
                return [[1.0]]

            monkeypatch.setattr(
                "oncall.application.incident_memory.MilvusKnowledgeIndex", lambda _name: Index()
            )
            monkeypatch.setattr(
                "oncall.application.incident_memory.get_embedding_provider",
                lambda: SimpleNamespace(embed=embed),
            )
            await sync_procedure_index(db, candidate.id)
            version_id = f"{candidate.id}:v{candidate.version}"
            assert indexed[version_id]["project_scope"] == str(project.id)
            after = await builder.build(next_window.id, project.id, renewed.id, mode="investigate")
            assert after["incident_memory"]["procedures"][0]["procedure_id"] == str(candidate.id)
            assert after["incident_memory"]["procedures"][0]["procedure_version"] == 2
            db.add_all(
                [
                    ToolRun(
                        agent_run_id=report.id,
                        tool_name="search_logs",
                        params_hash=f"procedure-test-{index}",
                        status="ok",
                        procedure_id=candidate.id,
                        procedure_version=2,
                        procedure_step_id="step_1",
                    )
                    for index in range(2)
                ]
            )
            await db.commit()
            catalog = await list_incident_procedures(str(project.id), owner, db)
            stored = next(item for item in catalog if item["id"] == str(candidate.id))
            assert stored["usage_count"] == 1
            assert stored["versions"][1]["usage_count"] == 1
            await review_incident_procedure(
                str(project.id), str(candidate.id), "withdraw", owner, db
            )
            withdrawn = await builder.build(
                next_window.id, project.id, renewed.id, mode="investigate"
            )
            assert withdrawn["incident_memory"]["procedures"] == []
            await sync_procedure_index(db, candidate.id)
            assert indexed == {}
        finally:
            await db.execute(
                delete(BackgroundJob).where(
                    BackgroundJob.payload["conversation_id"].astext.in_(
                        select(Conversation.id.cast(String)).where(
                            Conversation.project_id == project.id
                        )
                    )
                )
            )
            await db.execute(
                delete(BackgroundJob).where(
                    BackgroundJob.payload["procedure_id"].astext.in_(
                        select(IncidentProcedure.id.cast(String)).where(
                            IncidentProcedure.project_id == project.id
                        )
                    )
                )
            )
            await db.delete(owner)
            await db.commit()

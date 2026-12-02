from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from oncall.api.main import review_incident_procedure
from oncall.application import incident_memory as memory
from oncall.bootstrap.config import get_settings
from oncall.infrastructure.db.models import (
    BackgroundJob,
    IncidentProcedure,
    IncidentProcedureRevision,
    Project,
    User,
)
from oncall.infrastructure.db.session import SessionFactory
from oncall.rag.milvus_store import MilvusKnowledgeIndex
from sqlalchemy import delete, select


@pytest.mark.integration
async def test_published_sop_survives_draft_and_switches_on_real_milvus(monkeypatch, service_gate):
    settings = get_settings()
    index = MilvusKnowledgeIndex(memory.PROCEDURE_COLLECTION)
    try:
        async with asyncio.timeout(12):
            await asyncio.to_thread(index._client().list_collections)
            async with SessionFactory() as db:
                await db.execute(select(1))
    except Exception:
        service_gate(False, "PostgreSQL or Milvus unavailable")

    if os.environ.get("ONCALL_TEST_REAL_EMBEDDING") == "1":
        (vector,) = await memory.get_embedding_provider().embed(["orders latency"])
    else:
        vector = [1.0] + [0.0] * (settings.embedding_dimension - 1)

        class FixtureEmbedding:
            async def embed(self, texts):
                return [vector for _ in texts]

        monkeypatch.setattr(settings, "embedding_api_key", "deterministic-fixture-vector")
        monkeypatch.setattr(memory, "get_embedding_provider", FixtureEmbedding)
    owner_id = project_id = method_id = None
    async with SessionFactory() as db:
        try:
            owner = User(username=f"procedure-milvus-{uuid4()}")
            db.add(owner)
            await db.flush()
            owner_id = owner.id
            project = Project(user_id=owner_id, name="Procedure Milvus verification", enabled=False)
            db.add(project)
            await db.flush()
            project_id = project.id
            v1 = {
                "title": "Original SOP",
                "trigger": "orders latency",
                "goal": "trace request",
                "steps": [],
            }
            method = IncidentProcedure(project_id=project_id, signature=uuid4().hex, body=v1)
            db.add(method)
            await db.flush()
            method_id = method.id
            db.add(IncidentProcedureRevision(procedure_id=method_id, version=1, body=v1))
            await db.commit()

            async def visible_versions():
                hits = await index.dense_search(vector, project_scope=str(project_id))
                return {hit["version_id"] for hit in hits}

            async def available():
                view = await memory.select_incident_memory(
                    db, owner_id, project_id, "orders latency", report=True
                )
                return [(item["procedure_version"], item["title"]) for item in view["procedures"]]

            await review_incident_procedure(str(project_id), str(method_id), "publish", owner, db)
            await memory.sync_procedure_index(db, method_id)
            assert await visible_versions() == {f"{method_id}:v1"}

            v2 = {**v1, "title": "Revised SOP"}
            method.status, method.version, method.body = "draft", 2, v2
            db.add(IncidentProcedureRevision(procedure_id=method_id, version=2, body=v2))
            await db.commit()
            assert await available() == [(1, "Original SOP")]
            assert await visible_versions() == {f"{method_id}:v1"}

            await review_incident_procedure(
                str(project_id), str(method_id), "publish", owner, db, expected_version=2
            )
            await memory.sync_procedure_index(db, method_id)
            assert await visible_versions() == {f"{method_id}:v2"}
            assert await available() == [(2, "Revised SOP")]

            await review_incident_procedure(str(project_id), str(method_id), "withdraw", owner, db)
            await memory.sync_procedure_index(db, method_id)
            assert await visible_versions() == set()
            assert await available() == []
        finally:
            await db.rollback()
            if method_id:
                await index.delete_document(str(method_id))
                await db.execute(
                    delete(BackgroundJob).where(
                        BackgroundJob.payload["procedure_id"].astext == str(method_id)
                    )
                )
            if project_id:
                await db.execute(delete(Project).where(Project.id == project_id))
            if owner_id:
                await db.execute(delete(User).where(User.id == owner_id))
            await db.commit()

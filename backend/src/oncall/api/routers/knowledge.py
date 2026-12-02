from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.api.deps import current_user
from oncall.api.shared import _uuid, s
from oncall.application.knowledge_service import KnowledgeService
from oncall.infrastructure.db.models import (
    BackgroundJob,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
)
from oncall.infrastructure.db.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/knowledge/documents")
async def documents(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    rows = await KnowledgeService(db).list_documents(user.id)
    return [
        {
            "id": str(x.id),
            "title": x.title,
            "status": x.status,
            "updated_at": x.updated_at,
        }
        for x in rows
    ]


@router.get("/api/knowledge/citations/{chunk_id}")
async def knowledge_citation(
    chunk_id: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Return the authoritative source chunk behind a chat citation.

    The response deliberately exposes the normalized chunk and nearby context,
    never local filesystem paths. Knowledge is workspace-shared in scope, while
    the current data model still uses the owning user as the access boundary.
    """
    row = await db.execute(
        select(KnowledgeChunk, KnowledgeDocumentVersion, KnowledgeDocument)
        .join(KnowledgeDocumentVersion, KnowledgeDocumentVersion.id == KnowledgeChunk.version_id)
        .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeDocumentVersion.document_id)
        .where(
            KnowledgeChunk.id == _uuid(chunk_id, "citation"), KnowledgeDocument.user_id == user.id
        )
    )
    result = row.first()
    if not result:
        raise HTTPException(404, "knowledge citation not found")
    chunk, version, document = result
    neighbors = list(
        (
            await db.scalars(
                select(KnowledgeChunk)
                .where(
                    KnowledgeChunk.version_id == chunk.version_id,
                    KnowledgeChunk.chunk_index.in_([chunk.chunk_index - 1, chunk.chunk_index + 1]),
                )
                .order_by(KnowledgeChunk.chunk_index.asc())
            )
        ).all()
    )

    def chunk_view(item: KnowledgeChunk, limit: int = 24000) -> dict:
        content = item.content or ""
        return {
            "chunk_id": str(item.id),
            "chunk_index": item.chunk_index,
            "heading_path": item.heading_path or [],
            "page_range": item.page_range,
            "content": content[:limit],
            "truncated": len(content) > limit,
        }

    return {
        **chunk_view(chunk),
        "title": document.title,
        "document_id": str(document.id),
        "version_id": str(version.id),
        "original_filename": version.original_filename,
        "parser_version": version.parser_version,
        "metadata": chunk.metadata_json or {},
        "neighbors": [chunk_view(item, 2400) for item in neighbors],
    }


@router.post("/api/knowledge/documents")
async def upload_document(
    file: UploadFile = File(...),
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    import tempfile
    from pathlib import Path

    filename = Path(file.filename or "upload.bin").name
    limit = s.knowledge_max_upload_mb * 1024 * 1024
    with tempfile.TemporaryDirectory(prefix="oncall-upload-") as td:
        path = Path(td) / filename
        size = 0
        with path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"file exceeds {s.knowledge_max_upload_mb} MiB limit")
                out.write(chunk)
        try:
            ver, job = await KnowledgeService(db).upload(user.id, path, filename)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return {"version_id": str(ver.id), "job_id": str(job.id), "status": ver.status}


@router.get("/api/knowledge/jobs/{jid}")
async def knowledge_job(
    jid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    from uuid import UUID

    job = await db.get(BackgroundJob, _uuid(jid))
    if not job or job.type not in ("rag_ingest", "knowledge_reindex"):
        raise HTTPException(404, "not found")
    try:
        version_id = UUID(str(job.payload.get("version_id")))
    except (TypeError, ValueError):
        raise HTTPException(404, "not found")
    ver = await db.scalar(
        select(KnowledgeDocumentVersion)
        .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeDocumentVersion.document_id)
        .where(KnowledgeDocumentVersion.id == version_id, KnowledgeDocument.user_id == user.id)
    )
    if not ver:
        raise HTTPException(404, "not found")
    return {
        "id": str(job.id),
        "type": job.type,
        "status": job.status,
        "attempts": job.attempts,
        "last_error": job.last_error,
        "updated_at": job.updated_at,
    }


@router.post("/api/knowledge/documents/{did}/reindex")
async def reindex_document(
    did: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    from uuid import uuid4

    from oncall.jobs.queue import JobQueue

    doc = await db.scalar(
        select(KnowledgeDocument).where(
            KnowledgeDocument.id == _uuid(did), KnowledgeDocument.user_id == user.id
        )
    )
    if not doc or not doc.active_version_id:
        raise HTTPException(404, "document/version not found")
    job = await JobQueue(db).enqueue(
        "knowledge_reindex",
        {"version_id": str(doc.active_version_id)},
        idempotency_key=f"reindex:{doc.active_version_id}:{uuid4()}",
        priority=40,
    )
    return {"job_id": str(job.id)}


@router.delete("/api/knowledge/documents/{did}")
async def delete_document(
    did: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    import shutil

    from oncall.rag.milvus_store import MilvusKnowledgeIndex

    doc = await db.scalar(
        select(KnowledgeDocument).where(
            KnowledgeDocument.id == _uuid(did), KnowledgeDocument.user_id == user.id
        )
    )
    if not doc:
        raise HTTPException(404, "not found")
    versions = list(
        (
            await db.scalars(
                select(KnowledgeDocumentVersion).where(
                    KnowledgeDocumentVersion.document_id == doc.id
                )
            )
        ).all()
    )
    index = MilvusKnowledgeIndex()
    try:
        # Delete by logical document in one operation.  Swallowing a Milvus
        # failure here leaves orphan vectors that can still be retrieved after
        # the PostgreSQL document has been deleted.
        await index.delete_document(str(doc.id))
    except Exception as exc:
        logger.exception("failed to remove knowledge vectors document=%s", doc.id)
        raise HTTPException(503, "知识库索引暂时不可用，请稍后重试") from exc
    roots = {__import__("pathlib").Path(v.raw_path).parent.parent for v in versions if v.raw_path}
    version_ids = [str(version.id) for version in versions]
    if version_ids:
        # Durable RAG jobs refer to versions through JSON, so they are invisible
        # to foreign-key cascades and would otherwise retry against deleted rows.
        await db.execute(
            delete(BackgroundJob).where(BackgroundJob.payload["version_id"].astext.in_(version_ids))
        )
    await db.delete(doc)
    await db.commit()
    for root in roots:
        try:
            shutil.rmtree(root)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("failed to remove knowledge source files root=%s", root)
    return {"ok": True}

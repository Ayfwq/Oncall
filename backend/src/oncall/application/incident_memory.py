from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from oncall.application.memory_policy import count_tokens
from oncall.bootstrap.config import get_settings
from oncall.infrastructure.db.models import (
    Conversation,
    Incident,
    IncidentEvidence,
    IncidentProcedure,
    IncidentProcedureRevision,
    Message,
    User,
)
from oncall.tools.definitions import ALLOWED_TOOLS
from oncall.rag.embedding import get_embedding_provider
from oncall.rag.milvus_store import MilvusKnowledgeIndex
from oncall.security.redact import redact_text

logger = logging.getLogger(__name__)
PROCEDURE_COLLECTION = "oncall_procedures_v1"
LANGUAGES = {"python", "java", "typescript", "javascript", "go", "rust", "sql", "bash"}
PROFILE_OPTIONS = {
    "report_language": {"zh", "en"},
    "chat_language": {"zh", "en"},
    "report_order": {"conclusion_first", "evidence_first"},
    "detail_level": {"brief", "standard", "detailed"},
    "example_language": LANGUAGES,
    "python_type_hints": {"prefer", "omit_when_optional"},
    "python_string_format": {"f_string", "format_method"},
    "code_example_style": {"minimal", "runnable"},
}
LIBRARY_ALIASES = {
    "aiohttp": {"aiohttp", "async http client aiohttp"},
    "asyncpg": {"asyncpg", "async pg"},
    "celery": {"celery"},
    "django": {"django"},
    "fastapi": {"fastapi"},
    "flask": {"flask"},
    "httpx": {"httpx", "http_x"},
    "pydantic": {"pydantic"},
    "psycopg": {"psycopg", "psycopg2"},
    "redis": {"redis", "redis_py"},
    "requests": {"requests"},
    "sqlalchemy": {"sqlalchemy"},
    "uvicorn": {"uvicorn"},
}
_LIBRARY_ALIAS_TO_CANONICAL = {
    alias: canonical
    for canonical, aliases in LIBRARY_ALIASES.items()
    for alias in aliases | {canonical}
}
_LIBRARY_KEY = re.compile(r"^library\.([a-z][a-z0-9_]{0,31})$")


class ProcedureStep(BaseModel):
    action: str = Field(min_length=1, max_length=500)
    tool: str
    expected: str = Field(min_length=1, max_length=500)
    evidence_ids: list[UUID] = Field(min_length=1, max_length=8)


class ProcedureDraft(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1, max_length=500)
    trigger: str = Field(min_length=1, max_length=500)
    preconditions: list[str] = Field(max_length=8)
    steps: list[ProcedureStep] = Field(min_length=1, max_length=8)
    success_signals: list[str] = Field(min_length=1, max_length=8)
    stop_conditions: list[str] = Field(min_length=1, max_length=8)


def _successful_tool_sources(observations: list[IncidentEvidence]) -> dict[UUID, str]:
    """Return only evidence that can support a reusable procedure step.

    Older rows were written only after successful calls and have no ``ok``
    field; they remain valid. New rows explicitly persist failed observations,
    which must never be promoted into a procedure recipe.
    """
    return {
        row.id: row.source
        for row in observations
        if row.source in ALLOWED_TOOLS - {"query_active_alerts", "search_knowledge"}
        and (not isinstance(row.data, dict) or "ok" not in row.data or row.data.get("ok") is True)
    }


def _procedure_search_text(body: dict) -> str:
    """Text used to find SOP candidates; exclude incident-specific evidence IDs."""
    raw_steps = body.get("steps")
    steps: list[Any] = raw_steps if isinstance(raw_steps, list) else []
    parts = [body.get("title"), body.get("trigger"), body.get("goal")]
    preconditions = body.get("preconditions")
    if isinstance(preconditions, list):
        parts.extend(preconditions)
    for step in steps:
        if isinstance(step, dict):
            parts.extend((step.get("action"), step.get("tool"), step.get("expected")))
    parts.extend(body.get("success_signals") or [])
    parts.extend(body.get("stop_conditions") or [])
    return "\n".join(str(item).strip() for item in parts if item)


def _procedure_terms(text: str) -> set[str]:
    return set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9_]+", text.casefold()))


def _procedure_signature(body: dict) -> str:
    normalized = " ".join(json.dumps(body, ensure_ascii=False, sort_keys=True).casefold().split())
    return hashlib.sha256(normalized.encode()).hexdigest()


async def published_procedure_revisions(
    db, project_id: UUID | None = None, ids: list[UUID] | None = None
) -> dict[UUID, IncidentProcedureRevision]:
    stmt = (
        select(IncidentProcedureRevision)
        .join(IncidentProcedure, IncidentProcedure.id == IncidentProcedureRevision.procedure_id)
        .where(
            IncidentProcedureRevision.status == "published",
            IncidentProcedure.status.in_(("draft", "published")),
        )
        .order_by(IncidentProcedureRevision.version.desc())
        .execution_options(populate_existing=True)
    )
    if project_id is not None:
        stmt = stmt.where(IncidentProcedure.project_id == project_id)
    if ids is not None:
        stmt = stmt.where(IncidentProcedure.id.in_(ids))
    result: dict[UUID, IncidentProcedureRevision] = {}
    for revision in (await db.scalars(stmt)).all():
        result.setdefault(revision.procedure_id, revision)
    return result


async def _find_procedure_candidates(db, project_id: UUID, body: dict) -> list[IncidentProcedure]:
    """Pair a new SOP with likely same-procedure memories before asking the LLM.

    Published memories use project-scoped Milvus similarity. Drafts and index
    outages use the PostgreSQL lexical fallback. PostgreSQL version/status is
    authoritative, so stale Milvus hits are discarded before comparison.
    """
    rows = (
        await db.scalars(
            select(IncidentProcedure)
            .where(
                IncidentProcedure.project_id == project_id,
                IncidentProcedure.status.in_(("draft", "published")),
            )
            .order_by(IncidentProcedure.id)
            .limit(500)
        )
    ).all()
    if not rows:
        return []
    by_id = {str(row.id): row for row in rows}
    wanted = _procedure_terms(_procedure_search_text(body))
    lexical = sorted(
        ((len(wanted & _procedure_terms(_procedure_search_text(row.body))), row) for row in rows),
        key=lambda item: (-item[0], str(item[1].id)),
    )
    lexical_rows = [row for score, row in lexical if score][:5]
    semantic_rows: list[IncidentProcedure] = []
    if get_settings().embedding_api_key:
        try:
            published = await published_procedure_revisions(db, project_id)
            if published:
                async with asyncio.timeout(3):
                    (vector,) = await get_embedding_provider().embed([_procedure_search_text(body)])
                    hits = await MilvusKnowledgeIndex(PROCEDURE_COLLECTION).dense_search(
                        vector, limit=8, project_scope=str(project_id)
                    )
                seen: set[UUID] = set()
                active_by_id = {str(key): rev for key, rev in published.items()}
                hit_ids = [
                    active_by_id[hit["document_id"]].procedure_id
                    for hit in hits
                    if hit.get("document_id") in active_by_id and hit["document_id"] not in by_id
                ]
                if hit_ids:
                    extra = (
                        await db.scalars(
                            select(IncidentProcedure).where(
                                IncidentProcedure.project_id == project_id,
                                IncidentProcedure.id.in_(hit_ids),
                            )
                        )
                    ).all()
                    by_id.update({str(row.id): row for row in extra})
                for hit in hits:
                    row = by_id.get(str(hit.get("document_id")))
                    active = published.get(row.id) if row else None
                    if (
                        row is None
                        or active is None
                        or hit.get("version_id") != f"{row.id}:v{active.version}"
                        or float(hit.get("score", 0)) < 0.35
                        or row.id in seen
                    ):
                        continue
                    semantic_rows.append(row)
                    seen.add(row.id)
                    if len(semantic_rows) == 5:
                        break
        except Exception:
            logger.warning(
                "Procedure candidate vector search unavailable for project %s; using PostgreSQL fallback",
                project_id,
                exc_info=True,
            )
    unique: dict[UUID, IncidentProcedure] = {}
    for row in (*semantic_rows, *lexical_rows):
        unique[row.id] = row
        if len(unique) >= 8:
            break
    return list(unique.values())


def _profile_path(user_id: UUID) -> Path:
    return get_settings().data_dir / "profiles" / f"{user_id}.json"


def read_profile(user_id: UUID) -> dict:
    try:
        profile = json.loads(_profile_path(user_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            "schema_version": 2,
            "user_id": str(user_id),
            "revision": 0,
            "preferences": {},
            "extensions": {},
        }
    if (
        not isinstance(profile, dict)
        or profile.get("user_id") != str(user_id)
        or profile.get("schema_version") not in (1, 2)
        or type(profile.get("revision")) is not int
        or not isinstance(profile.get("preferences"), dict)
    ):
        raise ValueError("invalid stored user profile")
    if profile.get("schema_version") == 2:
        extensions = profile.setdefault("extensions", {})
        if not isinstance(extensions, dict) or len(extensions) > 32:
            raise ValueError("invalid stored user profile extensions")
        for key, entry in extensions.items():
            if not isinstance(entry, dict) or not _valid_profile_extension(key, entry.get("value")):
                raise ValueError("invalid stored user profile extension")
            if (
                not isinstance(entry.get("source_message_id"), str)
                or not entry["source_message_id"]
                or type(entry.get("source_order")) is not int
                or entry["source_order"] < 0
            ):
                raise ValueError("invalid stored user profile extension metadata")
    else:
        profile["extensions"] = {}
    return profile


def _valid_preference(key: str, value) -> bool:
    if key == "frequent_languages":
        return value is None or (
            isinstance(value, list)
            and 0 < len(value) <= 8
            and all(isinstance(item, str) and item in LANGUAGES for item in value)
            and len(set(value)) == len(value)
        )
    return key in PROFILE_OPTIONS and (
        value is None or isinstance(value, str) and value in PROFILE_OPTIONS[key]
    )


def _canonical_library_key(key: str) -> str | None:
    match = _LIBRARY_KEY.fullmatch(key)
    if not match:
        return None
    canonical = _LIBRARY_ALIAS_TO_CANONICAL.get(match.group(1))
    return f"library.{canonical}" if canonical else None


def _valid_profile_extension(key: str, value) -> bool:
    canonical = _canonical_library_key(key)
    return canonical is not None and (value is None or type(value) is bool)


def merge_profile(user_id: UUID, changes: list[dict], originals: dict[str, Message]) -> None:
    profile = read_profile(user_id)
    preferences = profile["preferences"]
    extensions = profile.setdefault("extensions", {})
    changed = False
    for item in changes:
        if not isinstance(item, dict) or "value" not in item:
            continue
        key, value = item.get("key"), item["value"]
        source_id, quote = item.get("source_message_id"), item.get("quote")
        if not isinstance(key, str):
            continue
        if not isinstance(source_id, str) or not isinstance(quote, str) or not quote.strip():
            continue
        source = originals.get(source_id)
        if not source or quote not in source.content or redact_text(quote) != quote:
            continue
        order = int(source.created_at.timestamp() * 1_000_000)
        extension_key = _canonical_library_key(key)
        if extension_key:
            if not _valid_profile_extension(extension_key, value):
                continue
            key = extension_key
            target = extensions
            if key not in target and len(target) >= 32:
                continue
        elif _valid_preference(key, value):
            target = preferences
        else:
            continue
        old = target.get(key)
        if old and old["source_order"] >= order:
            continue
        target[key] = {"value": value, "source_message_id": source_id, "source_order": order}
        changed = True
    if not changed:
        return
    profile.update(
        schema_version=2,
        extensions=extensions,
        revision=profile["revision"] + 1,
        updated_at=datetime.now(UTC).isoformat(),
    )
    path = _profile_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as temp:
        name = temp.name
        json.dump(profile, temp, ensure_ascii=False)
        temp.flush()
        os.fsync(temp.fileno())
    try:
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


async def learn_closed_incident(db, model, payload: dict) -> None:
    incident_id = UUID(payload["incident_id"])
    conversation_id = UUID(payload["conversation_id"])
    cutoff = datetime.fromisoformat(payload["through_at"])
    conversation = await db.get(Conversation, conversation_id)
    incident = await db.get(Incident, incident_id)
    if not incident or not conversation:
        return
    if conversation.incident_id != incident_id or incident.resolved_at != cutoff:
        raise ValueError("invalid incident review binding")
    through_seq = payload.get("through_seq")
    message_query = select(Message).where(Message.conversation_id == conversation_id)
    if type(through_seq) is int and through_seq >= 0:
        message_query = message_query.where(Message.sequence <= through_seq)
    else:
        # Compatibility for review jobs enqueued before the sequence migration.
        message_query = message_query.where(Message.created_at <= cutoff)
    messages = (await db.scalars(message_query.order_by(Message.sequence, Message.id))).all()
    observations = (
        await db.scalars(
            select(IncidentEvidence)
            .where(
                IncidentEvidence.incident_id == incident_id,
                IncidentEvidence.type == "tool_observation",
                IncidentEvidence.observed_at <= cutoff,
            )
            .order_by(IncidentEvidence.observed_at, IncidentEvidence.id)
        )
    ).all()
    originals = {
        str(row.id): row
        for row in messages
        if row.role == "user" and row.channel in {"web", "feishu"}
    }
    tool_sources = _successful_tool_sources(observations)
    packet = [
        {"id": str(row.id), "role": row.role, "text": redact_text(row.content)}
        for row in messages
        if row.role != "user" or str(row.id) in originals
    ] + [
        {
            "id": str(row.id),
            "role": "tool",
            "tool": row.source,
            "eligible_as_sop_evidence": row.id in tool_sources,
            "summary": redact_text(row.summary),
            "result": redact_text(json.dumps(row.data, ensure_ascii=False, default=str)),
        }
        for row in observations
    ]
    changes, candidates = [], []
    batch: list[dict[str, Any]] = []
    used = 0
    for item in packet:
        cost = count_tokens(json.dumps(item, ensure_ascii=False))
        if cost > 40_000:
            raise ValueError("incident review message exceeds extraction limit")
        if batch and used + cost > 40_000:
            result = await model.extract_incident_memory(batch)
            changes.extend(result["profile_changes"])
            candidates.extend(result["procedures"])
            batch, used = [], 0
        batch.append(item)
        used += cost
    if batch:
        result = await model.extract_incident_memory(batch)
        changes.extend(result["profile_changes"])
        candidates.extend(result["procedures"])
    for raw in candidates:
        try:
            draft = ProcedureDraft.model_validate(raw)
        except ValidationError:
            continue
        if all(step.tool == "query_incident_context" for step in draft.steps):
            continue
        if any(
            tool_sources.get(ref) != step.tool for step in draft.steps for ref in step.evidence_ids
        ):
            continue
        body = draft.model_dump(mode="json")
        for number, step in enumerate(body["steps"], 1):
            step.pop("evidence_ids")
            step["step_id"] = f"step_{number}"
        signature = _procedure_signature(body)
        refs = sorted({str(ref) for step in draft.steps for ref in step.evidence_ids})
        decision = {"action": "merge"}
        base_version = None
        row = await db.scalar(
            select(IncidentProcedure).where(
                IncidentProcedure.project_id == incident.project_id,
                IncidentProcedure.signature == signature,
            )
        )
        if row is None:
            published = await published_procedure_revisions(db, incident.project_id)
            active = next(
                (
                    item
                    for item in published.values()
                    if _procedure_signature(item.body) == signature
                ),
                None,
            )
            if active:
                await db.scalar(
                    select(IncidentProcedure.id)
                    .where(IncidentProcedure.id == active.procedure_id)
                    .with_for_update()
                )
                confirmed = (
                    await published_procedure_revisions(db, ids=[active.procedure_id])
                ).get(active.procedure_id)
                if not confirmed or confirmed.id != active.id:
                    raise ValueError("published procedure changed during review; retry")
                previous = set(confirmed.sources.get(str(incident_id), []))
                confirmed.sources = {
                    **confirmed.sources,
                    str(incident_id): sorted(previous | set(refs)),
                }
                continue
        if row is None:
            similar = await _find_procedure_candidates(db, incident.project_id, body)
            decision = {"action": "add"}
            if similar:
                decision = await model.compare_incident_procedures(
                    body,
                    [
                        {
                            "procedure_id": str(item.id),
                            "procedure_version": item.version,
                            **item.body,
                        }
                        for item in similar
                    ],
                )
                if not isinstance(decision, dict) or decision.get("action") not in (
                    "add",
                    "merge",
                    "revise",
                    "no_change",
                    "conflict",
                ):
                    raise ValueError("invalid procedure comparison")
                if decision["action"] in ("merge", "revise", "no_change", "conflict"):
                    match = next(
                        (item for item in similar if str(item.id) == decision.get("procedure_id")),
                        None,
                    )
                    if match is None:
                        raise ValueError("procedure comparison selected an unknown candidate")
                    base_version = decision.get("base_version", match.version)
                    if type(base_version) is not int or base_version != match.version:
                        raise ValueError("procedure comparison used a stale candidate version")
                    row = match
        action = decision.get("action", "add")
        if row is not None:
            base_version = row.version
        conflict_target_id = row.id if action == "conflict" and row else None
        if action == "conflict":
            # Preserve both methods as a visible, unpublished draft. A human
            # must publish it explicitly after resolving the difference.
            row = None
        elif row is not None and action in ("merge", "revise", "no_change"):
            # The LLM comparison happened before taking a database lock. Re-read
            # the exact candidate under row lock and reject a stale decision so a
            # concurrent revision cannot be silently overwritten.
            row = await db.scalar(
                select(IncidentProcedure)
                .where(IncidentProcedure.id == row.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None or row.version != base_version:
                raise ValueError("procedure changed during comparison; retry review")
        if row is None or action == "add":
            row = IncidentProcedure(
                project_id=incident.project_id,
                signature=signature,
                body=body,
                sources={str(incident_id): refs},
                version=1,
                status="draft",
                review_note=(
                    str(decision.get("reason") or "与已有程序记忆存在不确定差异，需人工核对。")[
                        :1000
                    ]
                    if action == "conflict"
                    else ""
                ),
                related_procedure_id=conflict_target_id,
            )
            db.add(row)
            await db.flush()
            db.add(
                IncidentProcedureRevision(
                    procedure_id=row.id,
                    version=row.version,
                    body=body,
                    sources={str(incident_id): refs},
                    status=row.status,
                )
            )
        elif action == "revise":
            old_version = row.version
            prior = await db.scalar(
                select(IncidentProcedureRevision).where(
                    IncidentProcedureRevision.procedure_id == row.id,
                    IncidentProcedureRevision.version == old_version,
                )
            )
            if prior is None:
                db.add(
                    IncidentProcedureRevision(
                        procedure_id=row.id,
                        version=old_version,
                        body=row.body,
                        sources=row.sources or {},
                        status=row.status,
                    )
                )
                await db.flush()
            row.signature = signature
            row.body = body
            row.version = old_version + 1
            row.status = "draft"
            row.review_note = ""
            row.related_procedure_id = None
            row.sources = {str(incident_id): refs}
            db.add(
                IncidentProcedureRevision(
                    procedure_id=row.id,
                    version=row.version,
                    body=body,
                    sources=row.sources,
                    status="draft",
                )
            )
        elif action in ("merge", "no_change"):
            previous_refs = set(row.sources.get(str(incident_id), []))
            row.sources = {
                **row.sources,
                str(incident_id): sorted(previous_refs | set(refs)),
            }
            current_revision = await db.scalar(
                select(IncidentProcedureRevision).where(
                    IncidentProcedureRevision.procedure_id == row.id,
                    IncidentProcedureRevision.version == row.version,
                )
            )
            if current_revision:
                current_revision.sources = row.sources
        await db.flush()
    # Serialize cross-window profile JSON replacement only for the short file
    # update, never while waiting for model extraction/comparison.
    await db.scalar(select(User.id).where(User.id == conversation.user_id).with_for_update())
    merge_profile(conversation.user_id, changes, originals)
    await db.commit()


async def sync_procedure_index(db, procedure_id: UUID) -> None:
    index = MilvusKnowledgeIndex(PROCEDURE_COLLECTION)
    for _attempt in range(3):
        current = (await published_procedure_revisions(db, ids=[procedure_id])).get(procedure_id)
        if current is None:
            await index.delete_document(str(procedure_id))
            if procedure_id not in await published_procedure_revisions(db, ids=[procedure_id]):
                await db.commit()
                return
            continue

        version = current.version
        project_id = await db.scalar(
            select(IncidentProcedure.project_id).where(IncidentProcedure.id == procedure_id)
        )
        if project_id is None:
            continue
        body = dict(current.body)
        content = _procedure_search_text(body)
        (vector,) = await get_embedding_provider().embed([content])
        version_id = f"{procedure_id}:v{version}"
        # Network calls run without a DB row lock. PostgreSQL remains the source
        # of truth, so recheck version/status after the external index update.
        await index.delete_document(str(procedure_id))
        await index.upsert(
            [
                {
                    "id": version_id,
                    "document_id": str(procedure_id),
                    "version_id": version_id,
                    "project_scope": str(project_id),
                    "title": body["title"],
                    "page_range": "",
                    "content": content,
                    "dense": vector,
                }
            ]
        )
        latest = (await published_procedure_revisions(db, ids=[procedure_id])).get(procedure_id)
        if latest and latest.version == version:
            await db.commit()
            return

    raise RuntimeError("procedure changed repeatedly while syncing Milvus index")


def select_profile(user_id: UUID, *, report: bool) -> dict:
    keys = (
        {"report_language", "report_order"}
        if report
        else {
            "chat_language",
            "example_language",
            "frequent_languages",
            "python_type_hints",
            "python_string_format",
            "code_example_style",
        }
    )
    try:
        stored_profile = read_profile(user_id)
        profile = stored_profile["preferences"]
        extension_entries = stored_profile.get("extensions", {})
    except (OSError, ValueError):
        logger.warning("Could not read the stored profile for user %s", user_id)
        profile = {}
        extension_entries = {}
    preferences = {
        key: entry["value"]
        for key, entry in profile.items()
        if key in keys | {"detail_level"}
        and isinstance(entry, dict)
        and entry.get("value") is not None
        and _valid_preference(key, entry["value"])
    }
    extension_values: dict[str, Any] = {}
    profile_budget = get_settings().memory_facts_tokens
    for key, entry in sorted(extension_entries.items(), key=lambda item: item[0]):
        if (
            not isinstance(entry, dict)
            or entry.get("value") is None
            or not _valid_profile_extension(key, entry.get("value"))
        ):
            continue
        proposed = {**extension_values, key: entry["value"]}
        if count_tokens(json.dumps(proposed, ensure_ascii=False)) <= profile_budget:
            extension_values = proposed
    if extension_values:
        preferences["extensions"] = extension_values
    return preferences


async def select_incident_memory(
    db, user_id: UUID, project_id: UUID, query: str, *, report: bool
) -> dict:
    preferences = select_profile(user_id, report=report)
    rows = list((await published_procedure_revisions(db, project_id)).values())

    def terms(value):
        return set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9_]+", value.casefold()))

    query_terms = terms(query)
    matches = [
        (len(query_terms & terms(f"{row.body['trigger']} {row.body['goal']}")), row) for row in rows
    ]
    ranked = sorted(matches, key=lambda item: (-item[0], str(item[1].procedure_id)))
    selected = [row for score, row in ranked[:2] if score]
    if rows and query.strip() and get_settings().embedding_api_key:
        try:
            async with asyncio.timeout(2):
                (vector,) = await get_embedding_provider().embed([query])
                hits = await MilvusKnowledgeIndex(PROCEDURE_COLLECTION).dense_search(
                    vector, limit=8, project_scope=str(project_id)
                )
            allowed = {str(row.procedure_id): row for row in rows}
            semantic = [
                allowed[hit["document_id"]]
                for hit in hits
                if hit.get("document_id") in allowed
                and hit.get("version_id")
                == f"{hit['document_id']}:v{allowed[hit['document_id']].version}"
                and hit["score"] >= 0.5
            ]
            unique = {row.procedure_id: row for row in semantic + selected}
            selected = list(unique.values())[:2]
        except Exception:
            logger.warning("Procedure vector search unavailable for project %s", project_id)
    versions = [(row.procedure_id, row.version) for row in selected]
    ids = [key for key, _ in versions]
    by_id = await published_procedure_revisions(db, project_id, ids) if ids else {}
    procedures = []
    for key, version in versions:
        row = by_id.get(key)
        if not row or row.version != version:
            continue
        body = dict(row.body)
        body["steps"] = [
            {"step_id": step.get("step_id") or f"step_{index}", **step}
            for index, step in enumerate(body.get("steps", []), 1)
        ]
        procedures.append(
            {
                "procedure_id": str(row.procedure_id),
                "procedure_version": row.version,
                **body,
            }
        )
    return {
        "preferences": preferences,
        "procedures": procedures,
    }

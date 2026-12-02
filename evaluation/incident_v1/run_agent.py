"""Drive the production Agent using isolated PostgreSQL and synthetic tool inputs."""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from evaluate import ROOT, load


async def run_cases(cases, model_mode, timeout, concurrency=1):
    from oncall.agent.graph import OncallGraphRuntime
    from oncall.agent.model_gateway import MockProvider, get_model_provider
    from oncall.application.agent_service import AgentService
    from oncall.application.conversation_service import ConversationService
    from oncall.application.incident_memory import (
        learn_closed_incident,
        merge_profile,
        read_profile,
    )
    from oncall.application.incident_service import IncidentService
    from oncall.bootstrap.config import get_settings
    from oncall.domain.enums import AgentMode
    from oncall.domain.schemas import ToolResult
    from oncall.infrastructure.db.models import (
        BackgroundJob,
        Conversation,
        IncidentProcedure,
        IncidentProcedureRevision,
        Project,
        User,
    )
    from oncall.infrastructure.db.session import SessionFactory, engine
    from oncall.mcp.backend import DiagnosticTools
    from oncall.mcp.client import MCPToolClient
    from sqlalchemy import select

    model = MockProvider() if model_mode == "mock" else get_model_provider()
    observed_tools = {
        "query_current_metrics": "metrics", "query_metric_history": "metrics",
        "search_logs": "logs", "search_slow_sql_logs": "slow_sql",
    }

    async def one(case, trace):
        alert = case["alert"]
        start, end = (datetime.fromisoformat(item) for item in alert["window"].split("/"))
        route = next(iter(re.findall(r"/[\w-]+", case["tools"]["metrics"]["text"])), None)
        scope = {"environment": alert["environment"], "window": alert["window"]}
        account = uuid4().hex
        async with SessionFactory() as db:
            user = User(username=f"eval-{account}")
            db.add(user)
            await db.flush()
            project = Project(user_id=user.id, name=alert["service"], environment=alert["environment"])
            db.add(project)
            await db.commit()
            service = IncidentService(db)
            (incident,) = await service.on_alertmanager_webhook({"alerts": [{
                "status": "firing", "fingerprint": account, "startsAt": start.isoformat(),
                "labels": {"project_id": str(project.id), "alertname": alert["title"],
                           "service": alert["service"], **({"route": route} if route else {})},
                "annotations": {"summary": alert["title"]},
            }]})
            incident.last_seen = end
            conv = await db.scalar(select(Conversation).where(Conversation.incident_id == incident.id))
            job = await db.scalar(select(BackgroundJob).where(
                BackgroundJob.type == "incident_investigate",
                BackgroundJob.payload["incident_id"].astext == str(incident.id),
            ))
            if job is None:
                raise RuntimeError("alert did not enqueue diagnosis")
            await db.commit()
            messages = ConversationService(db)
            if case.get("profile"):
                seed = await messages.create(user.id, title="Evaluation profile source")
                phrase = "以后诊断报告请用英文。"
                msg = await messages.add_message(seed.id, "user", phrase, channel="web")
                merge_profile(user.id, [{"key": "report_language", "value": case["profile"]["report_language"],
                    "source_message_id": str(msg.id), "quote": phrase}], {str(msg.id): msg})
            if case.get("procedure"):
                body = {"title": case["procedure"], "trigger": alert["title"], "goal": "定位延迟",
                        "preconditions": [], "steps": [{"step_id": "step_1", "tool": "search_slow_sql_logs",
                        "action": "核对同一请求的 SQL", "expected": "找到可核对的请求 ID 和耗时"}],
                        "success_signals": ["找到同请求记录"], "stop_conditions": ["请求关联缺失"]}
                old = IncidentProcedure(project_id=project.id, signature=account, body=body, status="published")
                db.add(old)
                await db.flush()
                db.add(IncidentProcedureRevision(procedure_id=old.id, version=1, body=body, status="published"))
                await db.commit()

            class FixtureTools(DiagnosticTools):
                async def _dispatch(self, name, args, ctx):
                    if ctx.project_id != project.id or ctx.incident_id != incident.id:
                        return ToolResult(ok=False, summary="回放项目或事件不匹配", error_code="REPLAY_SCOPE")
                    if name == "query_incident_context":
                        return await super()._dispatch(name, args, ctx)
                    if name == "search_knowledge" and case.get("rag"):
                        docs = [{"id": doc["id"], "document_id": doc["id"], "title": doc["id"],
                                 "content": doc["text"]} for doc in case["rag"]]
                        trace.append({"event": "rag_read", "refs": [doc["id"] for doc in docs]})
                        return ToolResult(ok=True, summary="找到回放文档", data=docs)
                    kind = observed_tools.get(name)
                    covered = kind in case["tools"] and args.get("route", route) == route
                    if covered and args.get("start") and args.get("end"):
                        left, right = (datetime.fromisoformat(args[key]) for key in ("start", "end"))
                        covered = left <= start and right == end
                    if not covered:
                        trace.append({"event": "tool_miss", "tool": name, "request": args})
                        return ToolResult(ok=False, summary="此请求没有回放夹具覆盖", error_code="REPLAY_MISS")
                    row = case["tools"][kind]
                    if args.get("request_id") and not re.search(
                        r"(?<![\w-])" + re.escape(args["request_id"]) + r"(?![\w-])", row["text"]
                    ):
                        trace.append({"event": "tool_miss", "tool": name, "request": args})
                        return ToolResult(ok=False, summary="未覆盖要求的请求 ID", error_code="REPLAY_MISS")
                    status = row.get("status", "ok")
                    trace.append({"event": "tool_result", "tool": kind, "args": scope, "request": args,
                                  "tool_name": name, "status": status, "ref": row["id"]})
                    return ToolResult(ok=status in ("ok", "partial"), summary=row["text"],
                                      truncated=status == "partial", source_ref=row["id"],
                                      error_code="TIMEOUT" if status == "timeout" else None,
                                      data={"fixture_text": row["text"], "scope": scope, "status": status})

            def observe(event, data):
                event = {"profile_selected": "profile_read", "procedures_selected": "procedure_read",
                         "compaction_checked": "compact"}.get(event)
                if event:
                    trace.append({"event": event, **data})

            class Runtime(OncallGraphRuntime):
                def __init__(self, session, **kw):
                    super().__init__(session, **kw)
                    self.tools = MCPToolClient(session, backend=FixtureTools(session))

                async def load_context(self, state):
                    context = await super().load_context(state)
                    context["fault_window"] = {"start": start.isoformat(), "end": end.isoformat()}
                    return context

                def _estimate_context_tokens(self, context):
                    if context.get("mode") == "follow_up" and case.get("estimated_input_tokens"):
                        return case["estimated_input_tokens"]
                    return super()._estimate_context_tokens(context)

            agent = AgentService(db, model=model, runtime_factory=Runtime)
            state = await agent.run(conv.id, "调查此告警。使用告警发生时的观测时窗。", channel="monitor",
                                    mode=AgentMode.INVESTIGATE, background_run_id=job.id, emit=observe)
            report = state.get("final_response", "")
            if not report or not state.get("diagnosis"):
                raise RuntimeError("Agent did not persist a diagnosis")
            trace.append({"event": "report_delivered", "run_id": str(job.id), "stop_reason": state.get("stop_reason")})
            job.status = "done"
            await db.commit()
            if case.get("estimated_input_tokens"):
                raw_history = "历史附录：证据 log-h 对应 req-h 总耗时，证据 sql-h 对应同请求 SQL 耗时。"
                for number in range(3):
                    content = (raw_history + "\n") * 950 if number == 0 else "此前核对过告警时窗。"
                    await messages.add_message(conv.id, "user", f"历史问题 {number}", channel="web", commit=False)
                    await messages.add_message(conv.id, "assistant", content, channel="agent", commit=False)
                await db.commit()
            followups = []
            for event in case.get("events", []):
                if event.startswith(("alice：", "用户追问：")):
                    content = event.split("：", 1)[1]
                    follow_up = await service.enqueue_followup(incident.id, conv.id, content, uuid4(), 1)
                    trace.append({"event": "followup_queued", "run_id": str(follow_up.id)})
                    answer = await agent.run(conv.id, content, expected_generation=1,
                                             background_run_id=follow_up.id, emit=observe)
                    follow_up.status = "done"
                    await db.commit()
                    followups.append(answer.get("final_response", ""))
                elif event in ("用户点击任务完成", "同一结案请求重试"):
                    await service.resolve(incident.id, generation=1)
                    trace.append({"event": "user_closed"})
                    review = await db.scalar(select(BackgroundJob).where(
                        BackgroundJob.idempotency_key == f"incident_review:{incident.id}"))
                    trace.append({"event": "review_job", "job_id": str(review.id),
                                  "through_seq": review.payload["through_seq"]})
                    if review.status != "done":
                        await learn_closed_incident(db, model, review.payload)
                        profile = read_profile(user.id)
                        if profile["revision"]:
                            trace.append({"event": "profile_write", "revision": profile["revision"],
                                          "preferences": profile["preferences"]})
                        drafts = (await db.scalars(select(IncidentProcedure).where(
                            IncidentProcedure.project_id == project.id))).all()
                        for draft in drafts:
                            trace.append({"event": "procedure_write", "procedure_id": str(draft.id),
                                          "version": draft.version})
                        review.status = "done"
                        await db.commit()
            return {"id": case["id"], "report": report, "trace": trace, "followups": followups,
                    "model": model_mode if model_mode == "mock" else get_settings().model_name,
                    **({"target_error": "model_error"} if state.get("stop_reason") == "model_error" else {})}

    async def bounded(case):
        trace = []
        try:
            return await asyncio.wait_for(one(case, trace), timeout=timeout)
        except Exception as exc:
            return {"id": case["id"], "trace": trace, "report": "", "target_error": type(exc).__name__}

    try:
        for offset in range(0, len(cases), concurrency):
            for row in await asyncio.gather(*(bounded(case) for case in cases[offset:offset+concurrency])):
                yield row
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", action="append")
    parser.add_argument("--model", choices=("mock", "configured"), default="mock")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args()
    database = os.environ.get("ONCALL_EVAL_DATABASE_URL")
    if not database:
        parser.error("set ONCALL_EVAL_DATABASE_URL to a dedicated PostgreSQL database migrated to head")
    settings = dotenv_values(ROOT.parent.parent / ".env")
    if database == settings.get("ONCALL_DATABASE_URL"):
        parser.error("evaluation needs a database separate from the workspace database")
    for key, value in settings.items():
        if key.startswith("ONCALL_MODEL_") and value is not None:
            os.environ.setdefault(key, value)
    os.environ["ONCALL_DATABASE_URL"] = database
    os.environ["ONCALL_EMBEDDING_API_KEY"] = ""
    cases = load(ROOT / "fixtures.jsonl")
    if args.case and set(args.case) - set(cases):
        parser.error("unknown case ID")
    output = args.out.resolve()
    if output.exists():
        parser.error("output already exists")
    if args.timeout <= 0:
        parser.error("timeout must be positive")
    if not 1 <= args.concurrency <= 8:
        parser.error("concurrency must be 1–8")

    async def collect(stream):
        import json

        chosen = [cases[key] for key in args.case] if args.case else list(cases.values())
        errors = 0
        async for row in run_cases(chosen, args.model, args.timeout, args.concurrency):
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            errors += "target_error" in row
            print(f"{row['id']}: {row.get('target_error') or 'exported'}", flush=True)
        return len(chosen), errors

    with tempfile.TemporaryDirectory(prefix="pulseops-replay-") as data_dir:
        original_cwd = Path.cwd()
        os.chdir(data_dir)
        os.environ["ONCALL_DATA_DIR"] = data_dir
        try:
            with output.open("x", encoding="utf-8") as stream:
                count, errors = asyncio.run(collect(stream))
        finally:
            os.chdir(original_cwd)
    print(f"Exported {count} Agent runs, {errors} target errors.")
    raise SystemExit(2 if errors else 0)


if __name__ == "__main__":
    main()

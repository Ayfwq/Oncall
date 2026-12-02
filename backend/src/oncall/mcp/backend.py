from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.application.alert_labels import severity_label, status_label
from oncall.application.project_service import ProjectService
from oncall.domain.schemas import ToolResult
from oncall.infrastructure.db.models import (
    AgentRun,
    Conversation,
    Incident,
    IncidentEvidence,
    Project,
    RetrievalTrace,
    ToolRun,
)
from oncall.integrations.observability import RemoteObservabilityIntegration
from oncall.integrations.prometheus_api import PrometheusClient, project_metric_promql
from oncall.mcp.contracts import ALLOWED_TOOLS, validate_tool_args
from oncall.monitoring.signals import SUPPORTED_SIGNALS
from oncall.rag.retrieval import KnowledgeRetriever
from oncall.security.redact import redact_text


def _finite_metric_point(point) -> bool:
    if not isinstance(point, list | tuple) or len(point) != 2:
        return False
    try:
        return math.isfinite(float(point[1]))
    except (TypeError, ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class ToolExecutionContext:
    project_id: UUID | None
    incident_id: UUID | None
    agent_run_id: UUID
    procedure_id: UUID | None = None
    procedure_version: int | None = None
    procedure_step_id: str | None = None


class DiagnosticTools:
    def __init__(self, session: AsyncSession):
        self.session = session
        self._retriever: KnowledgeRetriever | None = None

    async def execute(
        self, name: str, args: dict, ctx: ToolExecutionContext, timeout: float = 15
    ) -> ToolResult:
        if name not in ALLOWED_TOOLS:
            return ToolResult(ok=False, summary="工具未授权", error_code="TOOL_NOT_ALLOWED")
        if name not in ("search_knowledge", "query_active_alerts") and not ctx.project_id:
            return ToolResult(
                ok=False, summary="该工具需要绑定 Project", error_code="PROJECT_REQUIRED"
            )
        start = time.perf_counter()
        params_hash = hashlib.sha256(
            json.dumps(args, sort_keys=True, default=str).encode()
        ).hexdigest()
        args_ok, args_error = validate_tool_args(name, args)
        if not args_ok:
            result = ToolResult(
                ok=False, summary=f"工具参数无效: {args_error}", error_code="INVALID_TOOL_ARGS"
            )
            status = "error"
        else:
            try:
                result = await asyncio.wait_for(self._dispatch(name, args, ctx), timeout=timeout)
                status = "ok" if result.ok else "error"
            except (TimeoutError, httpx.TimeoutException):
                result = ToolResult(ok=False, summary="工具执行超时", error_code="TIMEOUT")
                status = "timeout"
            except (
                Exception
            ) as exc:  # every failure is returned and audited, never leaked to the graph
                result = ToolResult(
                    ok=False,
                    summary="工具执行失败",
                    error_code="TOOL_ERROR",
                    data={"error": redact_text(str(exc))},
                )
                status = "error"
        result.summary = redact_text(result.summary)
        latency = (time.perf_counter() - start) * 1000
        result_size = (
            len(result.data)
            if isinstance(result.data, list | dict)
            else (0 if result.data is None else 1)
        )
        # Audit rows are best effort. A conversation/AgentRun can be deleted
        # while a durable worker is still collecting evidence; that should not
        # turn an otherwise valid read-only tool result into a failed Agent run.
        try:
            run_exists = await self.session.scalar(
                select(AgentRun.id).where(AgentRun.id == ctx.agent_run_id)
            )
            if run_exists:
                self.session.add(
                    ToolRun(
                        agent_run_id=ctx.agent_run_id,
                        tool_name=name,
                        params_hash=params_hash,
                        status=status,
                        summary=result.summary,
                        latency_ms=latency,
                        result_size=result_size,
                        truncated=result.truncated,
                        error_code=result.error_code,
                        procedure_id=ctx.procedure_id,
                        procedure_version=ctx.procedure_version,
                        procedure_step_id=ctx.procedure_step_id,
                    )
                )
                if name == "search_knowledge":
                    refs = []
                    if isinstance(result.data, list):
                        refs = [
                            {
                                "chunk_id": str(x.get("id", "")),
                                "document_id": str(x.get("document_id", "")),
                                "version_id": str(x.get("version_id", "")),
                                "title": x.get("title"),
                                "page_range": x.get("page_range"),
                                "score": x.get("rerank_score", x.get("rrf_score")),
                            }
                            for x in result.data[:20]
                        ]
                    self.session.add(
                        RetrievalTrace(
                            agent_run_id=ctx.agent_run_id,
                            project_id=ctx.project_id,
                            query=str(args.get("query", "")),
                            hit_count=len(refs),
                            refs=refs,
                            latency_ms=latency,
                            status="ok" if result.ok else "error",
                            error_code=result.error_code,
                        )
                    )
                await self.session.commit()
        except (IntegrityError, PendingRollbackError):
            # The parent AgentRun may have been removed between the existence
            # check and commit. Roll back only the audit transaction and keep
            # returning the tool evidence to the graph.
            await self.session.rollback()
        return result

    async def _active_alerts(self, ctx: ToolExecutionContext) -> ToolResult:
        run = await self.session.get(AgentRun, ctx.agent_run_id)
        conv = await self.session.get(Conversation, run.conversation_id) if run else None
        if not conv:
            return ToolResult(
                ok=False, summary="无法确认当前会话所属用户", error_code="CONVERSATION_REQUIRED"
            )
        rows = (
            await self.session.execute(
                select(Incident, Project.name)
                .join(Project, Project.id == Incident.project_id)
                .where(
                    Project.user_id == conv.user_id,
                    Incident.resolved_at.is_(None),
                    Incident.status.in_(["open", "investigating", "diagnosed"]),
                )
                .order_by(Incident.last_seen.desc(), Incident.id.desc())
                .limit(51)
            )
        ).all()
        alerts = [
            {
                "incident_id": str(inc.id),
                "project": project_name,
                "alertname": inc.anomaly_type,
                "resource": inc.resource_key,
                "severity": severity_label(inc.severity),
                "status": status_label(inc.status),
                "summary": inc.summary[:400],
                "last_seen": inc.last_seen.isoformat() if inc.last_seen else None,
            }
            for inc, project_name in rows[:50]
        ]
        return ToolResult(
            ok=True,
            summary=f"PulseOps 当前记录 {len(alerts)} 条未恢复告警事件"
            + ("（仅显示最近 50 条）" if len(rows) > 50 else ""),
            observed_at=datetime.now().astimezone(),
            data={"source": "pulseops_incidents", "alerts": alerts, "truncated": len(rows) > 50},
        )

    async def _incident_context(self, ctx: ToolExecutionContext) -> ToolResult:
        if not ctx.incident_id:
            return ToolResult(
                ok=False, summary="当前会话没有绑定告警事件", error_code="INCIDENT_REQUIRED"
            )
        incident = await self.session.get(Incident, ctx.incident_id)
        if not incident or incident.project_id != ctx.project_id:
            return ToolResult(
                ok=False, summary="告警事件不存在或不属于当前项目", error_code="INCIDENT_NOT_FOUND"
            )
        evidence = list(
            (
                await self.session.scalars(
                    select(IncidentEvidence)
                    .where(IncidentEvidence.incident_id == incident.id)
                    .order_by(IncidentEvidence.observed_at.desc())
                    .limit(20)
                )
            ).all()
        )
        alert_evidence = await self.session.scalar(
            select(IncidentEvidence)
            .where(
                IncidentEvidence.incident_id == incident.id,
                IncidentEvidence.type.in_(("alertmanager", "alertmanager_reopened")),
            )
            .order_by(IncidentEvidence.observed_at.desc(), IncidentEvidence.id.desc())
            .limit(1)
        )
        alerts = (alert_evidence.data or {}).get("alerts", []) if alert_evidence else []
        data = {
            "incident": {
                "id": str(incident.id),
                "status": incident.status,
                "severity": incident.severity,
                "anomaly_type": incident.anomaly_type,
                "resource_key": incident.resource_key,
                "summary": incident.summary,
                "first_seen": incident.first_seen.isoformat(),
                "last_seen": incident.last_seen.isoformat(),
            },
            "alerts": [
                {
                    "fingerprint": x.get("fingerprint"),
                    "labels": x.get("labels", {}),
                    "annotations": x.get("annotations", {}),
                    "value": x.get("value"),
                }
                for x in alerts
            ],
            "evidence": [
                {
                    "type": x.type,
                    "source": x.source,
                    "observed_at": x.observed_at.isoformat(),
                    "summary": x.summary,
                }
                for x in evidence
            ],
        }
        return ToolResult(
            ok=True,
            summary=f"事件包含 Prometheus 告警和 {len(evidence)} 条已有证据",
            data=data,
        )

    @staticmethod
    def _metric_matches_groups(metric: str, groups: set[str]) -> bool:
        if not groups:
            return True
        if "gpu" in groups and metric.startswith("host.gpu."):
            return True
        prefixes = {
            "application": "app.",
            "process": "process.",
            "logs": "log.",
            "database": "db.",
        }
        if "host" in groups and metric.startswith("host.") and not metric.startswith("host.gpu."):
            return True
        return any(
            group in groups and metric.startswith(prefix) for group, prefix in prefixes.items()
        )

    async def _current_metrics(self, args: dict, ctx: ToolExecutionContext) -> ToolResult:
        if ctx.project_id is None:
            return ToolResult(ok=False, summary="当前会话未绑定项目", error_code="PROJECT_REQUIRED")
        requested = list(args.get("metrics") or sorted(SUPPORTED_SIGNALS))
        invalid = sorted(set(requested) - SUPPORTED_SIGNALS)
        if invalid:
            return ToolResult(
                ok=False, summary=f"未知指标: {', '.join(invalid)}", error_code="INVALID_METRIC"
            )
        groups = set(args.get("groups") or [])
        client = PrometheusClient()
        values: dict[str, list[dict]] = {}
        unsupported: list[str] = []
        for metric in requested:
            if self._metric_matches_groups(metric, groups):
                expression = project_metric_promql(metric, ctx.project_id)
                if expression is None:
                    unsupported.append(metric)
                    continue
                try:
                    values[metric] = await client.query(expression)
                except Exception as exc:
                    values[metric] = [{"error": str(exc)}]
        available = sum(
            any(_finite_metric_point(row.get("value")) for row in rows) for rows in values.values()
        )
        queried = sum(not any("error" in row for row in rows) for rows in values.values())
        return ToolResult(
            ok=available > 0,
            error_code=None
            if available
            else "NO_METRIC_SAMPLES"
            if queried
            else "METRICS_UNAVAILABLE",
            summary=f"Prometheus 当前查询 {queried}/{len(values)} 项成功，{available} 项有样本",
            data={"source": "prometheus", "metrics": values, "diagnostic_only": unsupported},
        )

    async def _metric_history(self, args: dict, ctx: ToolExecutionContext) -> ToolResult:
        if ctx.project_id is None:
            return ToolResult(ok=False, summary="当前会话未绑定项目", error_code="PROJECT_REQUIRED")
        metrics = list(args["metrics"])
        invalid = sorted(set(metrics) - SUPPORTED_SIGNALS)
        if invalid:
            return ToolResult(
                ok=False, summary=f"未知指标: {', '.join(invalid)}", error_code="INVALID_METRIC"
            )
        minutes = int(args.get("minutes", 30))
        end = datetime.now().astimezone()
        start = end - timedelta(minutes=minutes)
        if "start" in args:
            from oncall.domain.query_window import parse_window

            start, end = parse_window(args["start"], args["end"], days=7)
        client = PrometheusClient()
        series = []
        unsupported: list[str] = []
        for metric in metrics:
            expression = project_metric_promql(metric, ctx.project_id, route=args.get("route"))
            if expression is None:
                unsupported.append(metric)
                continue
            try:
                result = await client.query_range(
                    expression, start.isoformat(), (end - timedelta(microseconds=1)).isoformat()
                )
                if "start" in args:
                    # Prometheus may quantize the exclusive bound to milliseconds.
                    for item in result:
                        if "values" in item:
                            item["values"] = [
                                sample
                                for sample in item["values"]
                                if start.timestamp() <= float(sample[0]) < end.timestamp()
                            ]
                series.append({"metric": metric, "result": result})
            except Exception as exc:
                series.append({"metric": metric, "error": str(exc)})
        queried = sum("result" in item for item in series)
        with_samples = sum(
            any(
                _finite_metric_point(point)
                for row in item.get("result", [])
                for point in row.get("values", [])
            )
            for item in series
        )
        return ToolResult(
            ok=with_samples > 0,
            error_code=None
            if with_samples
            else "NO_METRIC_SAMPLES"
            if queried
            else "METRICS_UNAVAILABLE",
            summary=f"Prometheus 历史查询 {queried}/{len(metrics)} 项成功，{with_samples} 项有样本",
            data={
                "series": series,
                "diagnostic_only": unsupported,
                "route": args.get("route"),
                "window": {"start": start.isoformat(), "end": end.isoformat()},
            },
        )

    async def _dispatch(self, name: str, args: dict, ctx: ToolExecutionContext) -> ToolResult:
        if name == "query_active_alerts":
            return await self._active_alerts(ctx)
        if name == "search_knowledge":
            if self._retriever is None:
                # Reuse the DB session to load adjacent chunks for complete
                # command/procedure context windows.
                self._retriever = KnowledgeRetriever(self.session)
            return await self._retriever.search(
                str(args.get("query", "")), top_k=int(args.get("top_k", 5))
            )
        if name == "query_incident_context":
            return await self._incident_context(ctx)
        if name == "query_current_metrics":
            return await self._current_metrics(args, ctx)
        if name == "query_metric_history":
            return await self._metric_history(args, ctx)
        if ctx.project_id is None:
            return ToolResult(ok=False, summary="当前会话未绑定项目", error_code="PROJECT_REQUIRED")
        cfg = await ProjectService(self.session).runtime_config(ctx.project_id)
        observability = RemoteObservabilityIntegration(
            cfg.server, cfg.log_sources, cfg.database_profiles
        )
        if name == "search_logs":
            return await observability.search_logs(
                str(args.get("query", "")),
                args.get("level"),
                int(args.get("since_minutes", 30)),
                int(args.get("limit", 200)),
                args.get("services"),
                bool(args.get("group_by_signature", True)),
                start=args.get("start"),
                end=args.get("end"),
                request_id=args.get("request_id"),
            )
        if name == "search_slow_sql_logs":
            return await observability.search_slow_sql_logs(args)
        if name == "query_database_health":
            return await observability.query_database(
                args.get("checks"), int(args.get("slow_query_limit", 10))
            )
        if name == "query_runtime_resources":
            return await observability.query_runtime_resources(
                args.get("services"), args.get("checks"), int(args.get("top_n", 5))
            )
        raise KeyError(name)

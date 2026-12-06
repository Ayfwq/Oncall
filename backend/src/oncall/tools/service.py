from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.application.alert_labels import severity_label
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
from oncall.tools.context import ToolExecutionContext
from oncall.tools.definitions import ALLOWED_TOOLS, validate_tool_args
from oncall.monitoring.signals import SUPPORTED_SIGNALS
from oncall.rag.retrieval import KnowledgeRetriever
from oncall.security.redact import redact_text

logger = logging.getLogger(__name__)


def _finite_metric_point(point) -> bool:
    if not isinstance(point, list | tuple) or len(point) != 2:
        return False
    try:
        return math.isfinite(float(point[1]))
    except (TypeError, ValueError, OverflowError):
        return False


class ToolService:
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
        projects = list(
            (
                await self.session.scalars(
                    select(Project).where(Project.user_id == conv.user_id)
                )
            ).all()
        )
        project_names = {str(project.id): project.name for project in projects}
        observed_at = datetime.now().astimezone()
        try:
            source_alerts = await PrometheusClient().alerts()
        except Exception as exc:
            logger.warning("current Prometheus alerts unavailable", exc_info=exc)
            return ToolResult(
                ok=False,
                summary="Prometheus 当前告警查询失败，无法确认实时告警状态",
                observed_at=observed_at,
                data={"source": "prometheus"},
                error_code="ALERTS_UNAVAILABLE",
            )
        alerts = []
        for item in source_alerts:
            if item.get("state") != "firing":
                continue
            labels = item.get("labels") or {}
            project_id = str(labels.get("project_id") or "")
            if project_id not in project_names:
                continue
            alertname = str(labels.get("alertname") or "PrometheusAlert")
            annotations = item.get("annotations") or {}
            alerts.append(
                {
                    "project": project_names[project_id],
                    "alertname": alertname,
                    "resource": str(
                        labels.get("route")
                        or labels.get("instance")
                        or labels.get("service")
                        or labels.get("name")
                        or "default"
                    ),
                    "severity": severity_label(str(labels.get("severity") or "warning")),
                    "status": "告警中",
                    "summary": str(
                        annotations.get("summary")
                        or annotations.get("description")
                        or alertname
                    )[:400],
                    "active_at": item.get("activeAt"),
                    "last_seen": observed_at.isoformat(),
                    "value": item.get("value"),
                }
            )
        alerts.sort(key=lambda item: (item["project"], item["alertname"], item["resource"]))
        truncated = len(alerts) > 50
        alerts = alerts[:50]
        return ToolResult(
            ok=True,
            summary=f"Prometheus 当前记录 {len(alerts)} 条 firing 告警"
            + ("（仅显示前 50 条）" if truncated else ""),
            observed_at=observed_at,
            data={"source": "prometheus", "alerts": alerts, "truncated": truncated},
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
            # "service" is the user-facing alias for the application's HTTP
            # service signals; both names are part of the public tool contract.
            "service": "app.",
            "application": "app.",
            "container": "container.",
            "process": "process.",
            "logs": "log.",
            "database": "db.",
        }
        if "host" in groups and metric.startswith("host.") and not metric.startswith("host.gpu."):
            return True
        return any(
            group in groups and metric.startswith(prefix) for group, prefix in prefixes.items()
        )

    async def _project_metric_scope(self, project_id: UUID) -> dict[str, Any]:
        config = await ProjectService(self.session).runtime_config(project_id)
        route_label = next(
            (source.route_label for source in config.metrics_sources if source.enabled), None
        )
        compose_project = next(
            (
                str(source.parser_config.get("compose_project"))
                for source in config.log_sources
                if source.enabled and source.parser_config.get("compose_project")
            ),
            None,
        )
        compose_services = next(
            (
                list(source.parser_config.get("services") or [])
                for source in config.log_sources
                if source.enabled and source.parser_config.get("services")
            ),
            None,
        )
        return {
            "route_label": route_label,
            "compose_project": compose_project,
            "compose_services": compose_services,
        }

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
        scope = await self._project_metric_scope(ctx.project_id)
        values: dict[str, list[dict]] = {}
        unsupported: list[str] = []
        semaphore = asyncio.Semaphore(8)

        async def read_metric(metric: str) -> tuple[str, list[dict]] | None:
            if not self._metric_matches_groups(metric, groups):
                return None
            expression = project_metric_promql(metric, ctx.project_id, **scope)
            if expression is None:
                unsupported.append(metric)
                return None
            try:
                async with semaphore:
                    return metric, await client.query(expression)
            except Exception as exc:
                return metric, [{"error": str(exc)}]

        for row in await asyncio.gather(*(read_metric(metric) for metric in requested)):
            if row is not None:
                values[row[0]] = row[1]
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
        scope = await self._project_metric_scope(ctx.project_id)
        include_samples = bool(args.get("include_samples", False))
        series = []
        unsupported: list[str] = []
        for metric in metrics:
            expression = project_metric_promql(
                metric, ctx.project_id, route=args.get("route"), **scope
            )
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
                for item in result:
                    points = [
                        point for point in item.get("values", []) if _finite_metric_point(point)
                    ]
                    item["sample_count"] = len(points)
                    if points:
                        numeric = [float(point[1]) for point in points]
                        item["sample_bounds"] = [points[0], points[-1]]
                        item["min_value"] = min(numeric)
                        item["max_value"] = max(numeric)
                    if not include_samples:
                        item.pop("values", None)
                series.append({"metric": metric, "result": result})
            except Exception as exc:
                series.append({"metric": metric, "error": str(exc)})
        queried = sum("result" in item for item in series)
        with_samples = sum(
            any(
                int(row.get("sample_count", 0)) > 0
                or any(_finite_metric_point(point) for point in row.get("values", []))
                for row in item.get("result", [])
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

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.agent.context_builder import ContextBuilder
from oncall.agent.diagnostic_evidence import correlated_sql_sample, next_latency_check
from oncall.agent.model_gateway import ModelProvider, ModelServiceError, get_model_provider
from oncall.agent.prompts import DECISION_SCHEMA, STREAM_ANSWER_PROMPT, SYSTEM_PROMPT
from oncall.agent.router import classify_intent
from oncall.agent.state import OncallState
from oncall.application.alert_labels import localize_alert_answer, severity_label
from oncall.application.conversation_service import ConversationService
from oncall.application.memory_policy import count_tokens, trim_to_tokens
from oncall.bootstrap.config import get_settings
from oncall.domain.schemas import AgentDecision, DiagnosisReport, EvidenceItem, ToolResult
from oncall.infrastructure.db.models import (
    AgentRun,
    Diagnosis,
    Incident,
    IncidentEvidence,
    Notification,
)
from oncall.tools.context import ToolExecutionContext
from oncall.tools.client import MCPToolClient
from oncall.tools.definitions import ALLOWED_TOOLS
from oncall.monitoring.signals import SUPPORTED_SIGNALS
from oncall.security.redact import redact_text

logger = logging.getLogger(__name__)

BUDGETS = {
    "chat": (5, 4),
    "follow_up": (6, 5),
    "investigate": (10, 8),
}

_INCIDENT_QUERY_HINTS_BY_ALERT = {
    # These names mirror the centrally rendered Prometheus rules in
    # integrations/prometheus_api.py. Exact matches take precedence over the
    # fallback keyword hints below, so e.g. cAdvisor being down is not treated
    # as a generic container CPU problem.
    "OncallApplicationMetricsDown": "Python 应用 Prometheus /metrics 指标端点不可用 应用可用性 采集故障排查",
    "OncallHostExporterDown": "Node Exporter 服务器指标采集器不可用 主机监控故障排查",
    "OncallApplicationErrorRateHigh": "Python 应用 5xx 错误率过高 应用错误 排查处理方案",
    "OncallApplicationLatencyHigh": "Python 应用接口 P95 延迟过高 响应变慢 排查处理方案",
    "OncallHostCpuHigh": "服务器 CPU 使用率过高 高负载 热点进程 排查处理方案",
    "OncallHostMemoryHigh": "服务器内存使用率过高 内存不足 OOM 排查处理方案",
    "OncallHostDiskHigh": "服务器磁盘使用率过高 磁盘空间不足 排查处理方案",
    "OncallDatabaseDown": "PostgreSQL 数据库不可用 数据库连接失败 健康检查 排查处理方案",
    "OncallDatabaseConnectionsHigh": "PostgreSQL 数据库连接使用率过高 连接池耗尽 排查处理方案",
    "OncallDatabaseLockWait": "PostgreSQL 数据库锁等待 阻塞事务 排查处理方案",
    "OncallDatabaseDeadlocks": "PostgreSQL 数据库死锁 死锁累计 SQL 事务冲突 排查处理方案",
    "OncallDatabaseLongTransaction": "PostgreSQL 数据库长事务 pg_stat_activity 排查处理方案",
    "OncallDatabaseReplicationLagHigh": "PostgreSQL 数据库复制延迟过高 主从同步 排查处理方案",
    "OncallContainerMetricsDown": "cAdvisor Docker 容器指标采集器不可用 容器监控故障排查",
    "OncallContainerMemoryHigh": "Docker 容器内存使用率过高 OOM 内存限制 排查处理方案",
    "OncallContainerCpuHigh": "Docker 容器 CPU 使用率过高 高负载 热点进程 排查处理方案",
    "OncallContainerOomKilled": "Docker 容器发生 OOM 内存不足 容器被系统终止 排查处理方案",
}


def build_knowledge_query(state: OncallState) -> str:
    """Build a retrieval query from the incident, not from the worker sentence.

    The worker message is an instruction to the Agent ("investigate this
    incident"), not a description of the failure. Searching that instruction
    produces generic or unrelated SOP hits. Incident retrieval must instead
    carry the alert identity and human summary, plus a small set of domain
    terms that make the intent explicit to the hybrid retriever.
    """
    incident = state.get("incident_context") or {}
    current = " ".join(str(state.get("user_message") or "").strip().split())
    anomaly = " ".join(str(incident.get("anomaly_type") or "").strip().split())
    summary = " ".join(str(incident.get("summary") or "").strip().split())
    is_incident = bool(anomaly or summary or state.get("incident_id"))
    if not is_incident:
        return current[:1000]


def _current_metric_number(metrics: dict[str, Any], key: str) -> float | None:
    rows = metrics.get(key) or []
    if not isinstance(rows, list):
        return None
    for row in rows:
        raw = row.get("value") if isinstance(row, dict) else None
        if isinstance(raw, list) and len(raw) > 1:
            try:
                value = float(raw[1])
                if value == value and abs(value) != float("inf"):
                    return value
            except (TypeError, ValueError):
                continue
    return None


def _container_metric_number(
    metrics: dict[str, Any], key: str, container: dict[str, Any]
) -> float | None:
    rows = metrics.get(key) or []
    name = str(container.get("name") or "").lstrip("/")
    service = str(container.get("service") or "")
    for row in (rows if isinstance(rows, list) else []):
        if not isinstance(row, dict):
            continue
        labels = row.get("metric") or {}
        label_name = str(labels.get("name") or "").lstrip("/")
        label_service = labels.get("container_label_com_docker_compose_service")
        if name and label_name != name and (not service or label_service != service):
            continue
        raw = row.get("value")
        if isinstance(raw, list) and len(raw) > 1:
            try:
                value = float(raw[1])
                if value == value and abs(value) != float("inf"):
                    return value
            except (TypeError, ValueError):
                continue
    return None


def _bytes_text(value: float | None) -> str:
    if value is None:
        return "未采到"
    if abs(value) >= 1024**3:
        return f"{value / 1024**3:.1f} GiB"
    if abs(value) >= 1024**2:
        return f"{value / 1024**2:.1f} MiB"
    return f"{value:.0f} B"


def _percent_text(value: float | None) -> str:
    return "未采到" if value is None else f"{value:.1f}%"


def _number_text(value: float | None, suffix: str = "") -> str:
    return "未采到" if value is None else f"{value:.2f}{suffix}"


def _metrics_overview_answer(metric_data: dict[str, Any], runtime_data: dict[str, Any]) -> str:
    metrics = metric_data.get("metrics") or {}
    lines = ["我已读取绑定项目的实时监控数据。数值来自 Prometheus 和 Collector；无样本项标为‘未采到’。", "", "**主机**"]
    exporter_up = _current_metric_number(metrics, "host.exporter.up")
    host_cpu = _current_metric_number(metrics, "host.cpu.percent")
    host_mem = _current_metric_number(metrics, "host.memory.percent")
    host_available = _current_metric_number(metrics, "host.memory.available_bytes")
    host_disk = _current_metric_number(metrics, "host.disk.usage_percent")
    host_free = _current_metric_number(metrics, "host.disk.free_bytes")
    lines.append(f"- Node Exporter：{'UP' if exporter_up == 1 else 'DOWN' if exporter_up == 0 else '未采到'}。")
    lines.append(f"- CPU {_percent_text(host_cpu)}；内存 {_percent_text(host_mem)}（可用 {_bytes_text(host_available)}）；磁盘最高使用率 {_percent_text(host_disk)}（剩余 {_bytes_text(host_free)}）。")
    lines.append(
        "- 磁盘读/写 "
        + _bytes_text(_current_metric_number(metrics, "host.disk.read_bytes_per_sec"))
        + "/秒、"
        + _bytes_text(_current_metric_number(metrics, "host.disk.write_bytes_per_sec"))
        + "/秒；网络收/发 "
        + _bytes_text(_current_metric_number(metrics, "host.net.rx_bytes_per_sec"))
        + "/秒、"
        + _bytes_text(_current_metric_number(metrics, "host.net.tx_bytes_per_sec"))
        + "/秒；1 分钟负载 "
        + _number_text(_current_metric_number(metrics, "host.load.1m"))
        + "。"
    )

    app_up = _current_metric_number(metrics, "app.up")
    rps = _current_metric_number(metrics, "app.http.rps")
    error_rate = _current_metric_number(metrics, "app.http.error_rate")
    availability = _current_metric_number(metrics, "app.http.availability")
    p95 = _current_metric_number(metrics, "app.http.p95_ms")
    p99 = _current_metric_number(metrics, "app.http.p99_ms")
    lines.extend(["", "**HTTP 应用**"])
    lines.append(
        "- /metrics 抓取状态："
        + ("UP" if app_up == 1 else "DOWN" if app_up == 0 else "没有样本")
        + f"；请求速率 {('未采到' if rps is None else f'{rps:.3f} 次/秒')}；"
        + f"5xx 错误率 {_percent_text(None if error_rate is None else error_rate * 100)}；"
        + f"非 5xx 请求成功率 {_percent_text(availability)}；"
        + f"P95 {('未采到' if p95 is None else f'{p95:.1f} ms')}；"
        + f"P99 {('未采到' if p99 is None else f'{p99:.1f} ms')}。"
    )

    process_count = _current_metric_number(metrics, "process.target.count")
    process_alive = _current_metric_number(metrics, "process.target.alive")
    process_cpu = _current_metric_number(metrics, "process.target.cpu_percent_sum")
    process_rss = _current_metric_number(metrics, "process.target.rss_bytes_sum")
    process_vms = _current_metric_number(metrics, "process.target.virtual_memory_bytes_sum")
    process_fds = _current_metric_number(metrics, "process.target.open_fds_sum")
    process_uptime = _current_metric_number(metrics, "process.target.uptime_seconds")
    lines.extend(
        [
            "",
            "**应用进程**",
            f"- 存活进程 {('未采到' if process_alive is None else f'{process_alive:g}')} / 目标数 {('未采到' if process_count is None else f'{process_count:g}')}；"
            f"CPU {_percent_text(process_cpu)}；RSS {_bytes_text(process_rss)}；虚拟内存 {_bytes_text(process_vms)}；"
            f"打开文件数 {('未采到' if process_fds is None else f'{process_fds:g}')}；"
            f"运行时长 {('未采到' if process_uptime is None else f'{process_uptime / 3600:.1f} 小时')}。",
        ]
    )

    lines.extend(["", "**容器**"])
    runtime_containers = (runtime_data.get("containers") or []) if isinstance(runtime_data, dict) else []
    if not runtime_containers:
        # cAdvisor may still provide resource series when Docker lifecycle inspection fails.
        discovered: dict[str, dict[str, str]] = {}
        for row in metrics.get("container.status.last_seen") or []:
            if not isinstance(row, dict):
                continue
            labels = row.get("metric") or {}
            service = str(labels.get("container_label_com_docker_compose_service") or "")
            name = str(labels.get("name") or "").lstrip("/")
            if service or name:
                key = name or service
                discovered[key] = {"name": name or service, "service": service or name, "status": "未知"}
        runtime_containers = list(discovered.values())
    if runtime_containers:
        lines.append(f"- Collector 读取到 {len(runtime_containers)} 个容器：")
        for item in runtime_containers[:12]:
            service = item.get("service") or item.get("name") or "未知服务"
            state = item.get("status") or "未知"
            health = item.get("health_status")
            cpu = _container_metric_number(metrics, "container.cpu.percent", item)
            memory = _container_metric_number(metrics, "container.memory.usage_percent", item)
            memory_used = _container_metric_number(metrics, "container.memory.working_set_bytes", item)
            memory_limit = _container_metric_number(metrics, "container.memory.limit_bytes", item)
            disk = _container_metric_number(metrics, "container.disk.usage_bytes", item)
            net_rx = _container_metric_number(metrics, "container.network.rx_bytes_per_sec", item)
            net_tx = _container_metric_number(metrics, "container.network.tx_bytes_per_sec", item)
            if cpu is None:
                cpu = item.get("cpu_percent")
            if memory is None:
                memory = item.get("memory_percent")
            health_label = {"healthy": "健康", "unhealthy": "不健康", "starting": "启动中"}.get(health, health)
            suffix = f"，健康检查={health_label}" if health else ""
            memory_label = "未设置硬上限" if memory_limit == 0 else _percent_text(
                None if memory is None else float(memory)
            )
            memory_limit_label = "无硬上限" if memory_limit == 0 else _bytes_text(memory_limit)
            details = []
            if cpu is not None:
                details.append(f"CPU {float(cpu):.1f}%")
            if memory is not None:
                details.append(f"内存 {_percent_text(float(memory))}")
            if disk is not None:
                details.append(f"磁盘 {_bytes_text(float(disk))}")
            else:
                details.append("磁盘未采到")
            if memory_limit == 0:
                details.append(f"内存{memory_label}，用量/上限 {_bytes_text(memory_used)}/{memory_limit_label}")
            else:
                details.append(f"内存用量/上限 {_bytes_text(memory_used)}/{memory_limit_label}")
            details.append(f"网络收/发 {_bytes_text(net_rx)}/秒、{_bytes_text(net_tx)}/秒")
            lines.append(
                f"  - {service}: {state}{suffix}"
                + (f"；{'，'.join(details)}" if details else "")
            )
    else:
        count = _current_metric_number(metrics, "container.count")
        lines.append(
            "- "
            + (f"cAdvisor 有 {int(count)} 个运行中容器样本" if count is not None else "没有取得容器状态")
            + "；Collector 运行状态查询未返回容器列表。"
        )

    active = _current_metric_number(metrics, "db.connections.active")
    maximum = _current_metric_number(metrics, "db.connections.max")
    db_usage = _current_metric_number(metrics, "db.connections.utilization_percent")
    locks = _current_metric_number(metrics, "db.lock_waits")
    long_tx = _current_metric_number(metrics, "db.long_transactions")
    db_up = _current_metric_number(metrics, "db.up")
    deadlocks = _current_metric_number(metrics, "db.deadlocks_total")
    cache_hit = _current_metric_number(metrics, "db.cache_hit_percent")
    replication_lag = _current_metric_number(metrics, "db.replication_lag_seconds")
    lines.extend(["", "**PostgreSQL**"])
    if db_up is None:
        lines.append("- 未配置或未采到 PostgreSQL 指标。")
    else:
        connection = (
            "未采到连接数"
            if active is None or maximum is None
            else f"连接 {active:g}/{maximum:g}，使用率 {_percent_text(db_usage)}"
        )
        lines.append(
            f"- {'可连接' if db_up == 1 else '不可连接'}；{connection}；"
            f"锁等待 {('未采到' if locks is None else f'{locks:g}')}；"
            f"长事务 {('未采到' if long_tx is None else f'{long_tx:g}')}；"
            f"累计死锁 {('未采到' if deadlocks is None else f'{deadlocks:g}')}；"
            f"缓存命中率 {_percent_text(cache_hit)}；"
            f"复制延迟 {('未采到' if replication_lag is None else f'{replication_lag:.3f} 秒')}。"
        )
    diagnostics = metric_data.get("diagnostic_only") or []
    log_only = sorted(
        set(diagnostics)
        & {"log.collector.up", "log.error_count", "log.exception_count", "db.slow_queries"}
    )
    if log_only:
        lines.extend(
            [
                "",
                "**日志类信号（不属于 Prometheus 时序指标）**",
                "- 应用错误/异常日志与慢 SQL 需通过 Collector 日志工具读取；不会出现在 `/metrics` 的 PromQL 结果中。当前这类项目："
                + "、".join(log_only)
                + "。",
            ]
        )
    gpu_up = _current_metric_number(metrics, "host.gpu.exporter.up")
    if gpu_up is None:
        lines.extend(["", "**GPU**", "- 未采到 GPU exporter 指标（服务器未配置 GPU exporter 时属于预期情况）。"])
    lines.extend(
        [
            "",
            "说明：HTTP 抓取状态表示 Prometheus 能否读取 `/metrics`，不等同于完整业务链路可用性。没有 HTTP 请求样本时，请求率、5xx、成功率和 P95/P99 会显示‘未采到’，不会误报为 0。",
        ]
    )
    return "\n".join(lines)

    # Do not pollute an incident query with the generic monitor instruction.
    generic_monitor_message = current.startswith("请基于当前 Incident")
    parts = [x for x in (anomaly, summary) if x]
    if current and not generic_monitor_message:
        parts.append(current)
    hint = _INCIDENT_QUERY_HINTS_BY_ALERT.get(anomaly)
    if hint:
        parts.append(hint)
    parts.extend(("故障排查", "处理方案", "恢复验证"))
    return " ".join(dict.fromkeys(x for x in parts if x))[:1000]


def _citation_key(item: dict) -> str:
    return str(
        item.get("chunk_id")
        or item.get("id")
        or "|".join(
            str(item.get(key) or "") for key in ("document_id", "version_id", "title", "page_range")
        )
    )


def _citation_from_hit(item: dict, citation_id: str) -> dict:
    ref = {
        "citation_id": citation_id,
        "document_id": item.get("document_id", ""),
        "version_id": item.get("version_id"),
        "chunk_id": item.get("chunk_id") or item.get("id"),
        "title": item.get("title"),
        "page_range": item.get("page_range"),
        "score": item.get("rerank_score", item.get("rrf_score")),
    }
    content = str(item.get("content") or "").strip()
    if content:
        ref["excerpt"] = content[:800]
    return ref


def _merge_citations(existing: list[dict], hits: list[dict]) -> list[dict]:
    """Deduplicate retrieval hits while assigning stable, auditable KB ids."""
    refs: list[dict] = []
    seen: set[str] = set()
    for item in existing:
        if not isinstance(item, dict):
            continue
        key = _citation_key(item)
        if key in seen:
            continue
        seen.add(key)
        ref = dict(item)
        ref.setdefault("citation_id", f"KB-{len(refs) + 1}")
        refs.append(ref)
    for item in hits:
        if not isinstance(item, dict):
            continue
        key = _citation_key(item)
        if key in seen:
            continue
        seen.add(key)
        refs.append(_citation_from_hit(item, f"KB-{len(refs) + 1}"))
    return refs[:10]


def _citation_metadata(state: OncallState) -> dict:
    refs = [x for x in state.get("knowledge_refs", []) if isinstance(x, dict)]
    diagnosis = state.get("diagnosis") or {}
    used_items = diagnosis.get("knowledge_refs") if isinstance(diagnosis, dict) else None
    used_items = used_items if isinstance(used_items, list) else []
    used_ids = {
        str(x.get("citation_id"))
        for x in used_items
        if isinstance(x, dict) and x.get("citation_id")
    }
    used_chunks = {
        str(x.get("chunk_id")) for x in used_items if isinstance(x, dict) and x.get("chunk_id")
    }
    if not used_items:
        used_ids.update(re.findall(r"\bKB-\d+\b", str(state.get("final_response") or "")))
    citations = []
    for ref in refs:
        item = dict(ref)
        item["used_in_answer"] = bool(
            item.get("citation_id") in used_ids or item.get("chunk_id") in used_chunks
        )
        citations.append(item)
    used = [x for x in citations if x.get("used_in_answer")]
    status = "cited" if used else "retrieved_not_cited" if citations else "none"
    return {
        "citations": citations,
        "retrieved_citations": citations,
        "used_citations": used,
        "citation_status": status,
    }


def _selection_terms(value: str) -> set[str]:
    return set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9_]+", value.casefold()))


def _item_text(item: dict, fields: tuple[str, ...]) -> str:
    return " ".join(str(item.get(field) or "") for field in fields)


def _select_workspace_items(state: OncallState) -> dict:
    """Build a bounded view of notes/evidence without mutating the raw workspace.

    Active and failed work remains visible, the newest items retain continuity,
    and remaining slots go to lexical matches for the current question/goal.
    The original lists stay in State and in PostgreSQL for audit/recovery.
    """
    incident = state.get("incident_context") or {}
    query = " ".join(
        str(value or "")
        for value in (
            state.get("user_message"),
            state.get("goal"),
            incident.get("anomaly_type"),
            incident.get("summary"),
            *(state.get("focus") or []),
        )
    )
    wanted = _selection_terms(query)

    notes = [item for item in state.get("scratchpad", []) if isinstance(item, dict)]
    note_scores = [
        len(wanted & _selection_terms(_item_text(item, ("summary", "title", "question", "tool"))))
        for item in notes
    ]
    mandatory_note_indexes = {
        index
        for index, item in enumerate(notes)
        if str(item.get("status", "")).casefold() in {"active", "running", "pending", "failed"}
    }
    mandatory_note_indexes.update(range(max(0, len(notes) - 3), len(notes)))
    note_priority = sorted(
        mandatory_note_indexes,
        key=lambda index: (
            0
            if str(notes[index].get("status", "")).casefold() in {"active", "running", "pending"}
            else 1,
            -index,
        ),
    )
    chosen_notes = set(note_priority[:12])
    ranked_notes = sorted(
        (index for index in range(len(notes)) if index not in chosen_notes),
        key=lambda index: (-note_scores[index], -index),
    )
    for index in ranked_notes:
        if len(chosen_notes) >= 12:
            break
        if note_scores[index] > 0:
            chosen_notes.add(index)

    evidence = [item for item in state.get("evidence", []) if isinstance(item, dict)]
    evidence_scores = [
        len(wanted & _selection_terms(_item_text(item, ("summary", "source_tool", "type"))))
        for item in evidence
    ]
    chosen_evidence = set(range(max(0, len(evidence) - 2), len(evidence)))
    ranked_evidence = sorted(
        (index for index in range(len(evidence)) if index not in chosen_evidence),
        key=lambda index: (-evidence_scores[index], -index),
    )
    for index in ranked_evidence:
        if len(chosen_evidence) >= 10:
            break
        if evidence_scores[index] > 0:
            chosen_evidence.add(index)

    return {
        "selected_scratchpad": [notes[index] for index in sorted(chosen_notes)],
        "selected_evidence": [evidence[index] for index in sorted(chosen_evidence)],
    }


class OncallGraphRuntime:
    def __init__(self, session: AsyncSession, model: ModelProvider | None = None, emit=None):
        self.session = session
        self.model = model or get_model_provider()
        self.tools = MCPToolClient(session)
        self.tool_specs: list[dict] = []
        self.context = ContextBuilder(session)
        self.emit = emit  # optional sync callable emit(event_type:str, data:dict)

    def _emit(self, event_type: str, data: dict | None = None) -> None:
        if self.emit:
            try:
                self.emit(event_type, data or {})
            except Exception as exc:
                logger.warning(
                    "emit callback failed", extra={"event_type": event_type}, exc_info=exc
                )

    @staticmethod
    def _remaining_seconds(state: OncallState) -> float | None:
        raw = state.get("deadline_at")
        if not raw:
            return None
        try:
            deadline = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return 0.0
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        return (deadline.astimezone(UTC) - datetime.now(UTC)).total_seconds()

    @staticmethod
    def _trim_for_context(
        items: list | None,
        max_items: int = 8,
        max_chars: int = 400,
        field_limits: dict[str, int] | None = None,
    ) -> list:
        out = []
        field_limits = field_limits or {}
        for x in (items or [])[:max_items]:
            if not isinstance(x, dict):
                out.append(x)
                continue
            d = dict(x)
            for k, v in d.items():
                if isinstance(v, str) and len(v) > max_chars:
                    limit = field_limits.get(k, max_chars)
                    d[k] = v[:limit] + "…"
            out.append(d)
        return out

    def _context(self, state: OncallState, *, fit: bool = True) -> dict:
        context: dict[str, Any] = {
            k: state.get(k)
            for k in (
                "mode",
                "user_message",
                "project_id",
                "project_context",
                "incident_context",
                "previous_diagnosis",
                "conversation_summary",
                "working_messages",
                "long_term_facts",
                "incident_memory",
                "goal",
                "fault_window",
                "baseline_window",
                "focus",
                "constraints",
                "todos",
                "scratchpad",
                "decisions",
                "selected_memory_ids",
                "selected_knowledge_refs",
                "evidence",
                "called_tools",
                "tool_calls_used",
                "tool_budget",
                "tool_calls_left",
                "reason_steps_left",
                "knowledge_refs",
                "knowledge_hits",
                "knowledge_status",
                "knowledge_error",
                "intent",
                "route_reason",
                "requires_realtime",
                "requires_project",
            )
        }
        allowed = set(state.get("allowed_tools") or [])
        context["available_tools"] = [x for x in self.tool_specs if x["name"] in allowed]
        context["knowledge_hits"] = self._trim_for_context(
            state.get("knowledge_hits"),
            max_items=8,
            max_chars=1200,
            field_limits={"content": 1200, "context_text": 2400, "excerpt": 800},
        )
        context["scratchpad"] = self._trim_for_context(
            state.get("selected_scratchpad", state.get("scratchpad")),
            max_items=12,
            max_chars=400,
        )
        context["evidence"] = self._compact_evidence(
            state.get("selected_evidence", state.get("evidence"))
        )
        context["working_messages"] = [dict(m) for m in (context.get("working_messages") or [])]
        # The current question is already a dedicated field in the prompt.
        if (
            context["working_messages"]
            and context["working_messages"][-1].get("role") == "user"
            and context["working_messages"][-1].get("content") == context.get("user_message")
        ):
            context["working_messages"].pop()
        if fit:
            self._fit_context(context)
        return context

    @staticmethod
    def _compact_evidence(items: list | None) -> list[dict]:
        """Keep the newest evidence and bound bulky payloads without losing refs.

        Full tool responses remain in PostgreSQL. The model sees a bounded
        preview plus a stable evidence_id/source_ref so later turns can retrieve
        the original observation instead of silently treating a truncated body
        as complete.
        """
        bounded: list[dict] = []
        for raw in (items or [])[-10:]:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            for field in ("summary",):
                if isinstance(item.get(field), str) and len(item[field]) > 1000:
                    item[field] = item[field][:1000] + "…[摘要已截短]"
            data = item.get("data")
            if data is not None:
                serialized = json.dumps(data, ensure_ascii=False, default=str)
                if count_tokens(serialized) > 1200:
                    item["data"] = {
                        "truncated": True,
                        "preview": trim_to_tokens(serialized, 1000),
                    }
            bounded.append(item)
        return bounded

    async def _prepare_context(self, state: OncallState) -> dict:
        from oncall.application.memory_service import ConversationMemoryService

        context = self._context(state, fit=False)
        size = self._estimate_context_tokens(context)
        if state.get("incident_id") and size >= get_settings().memory_compact_at_tokens:
            try:
                remaining = self._remaining_seconds(state)
                async with asyncio.timeout(remaining):
                    summary_row = await ConversationMemoryService(
                        self.session, self.model
                    ).compact_if_needed(UUID(state["conversation_id"]), context_tokens=size)
                messages, summary = await self.context._load_messages(
                    UUID(state["conversation_id"]), UUID(state["incident_id"])
                )
                context["working_messages"] = [
                    {"role": message.role, "content": message.content} for message in messages
                ]
                if context["working_messages"] and context["working_messages"][-1] == {
                    "role": "user",
                    "content": state.get("user_message"),
                }:
                    context["working_messages"].pop()
                context["conversation_summary"] = summary
                self._emit(
                    "compaction_checked",
                    {
                        "input_tokens": size,
                        "through_seq": summary_row.through_seq if summary_row else None,
                    },
                )
            except Exception:
                await self.session.rollback()
                logger.exception("Incident context compaction failed")
        self._fit_context(context)
        return context

    @staticmethod
    def _estimate_context_tokens(context: dict) -> int:
        return count_tokens(json.dumps(context, ensure_ascii=False, default=str)) + max(
            count_tokens(SYSTEM_PROMPT + DECISION_SCHEMA), count_tokens(STREAM_ANSWER_PROMPT)
        )

    @staticmethod
    def _fit_context(context: dict) -> None:
        """Bound the payload before either decision or streaming model call."""
        limit = get_settings().memory_input_hard_limit_tokens
        prompt_tokens = max(
            count_tokens(SYSTEM_PROMPT + DECISION_SCHEMA),
            count_tokens(STREAM_ANSWER_PROMPT),
        )

        def size() -> int:
            return prompt_tokens + count_tokens(
                json.dumps(context, ensure_ascii=False, default=str)
            )

        while size() > limit:
            if context.get("knowledge_hits"):
                context["knowledge_hits"].pop()
            elif len(context.get("evidence") or []) > 2:
                context["evidence"].pop(0)
            elif context.get("previous_diagnosis"):
                context["previous_diagnosis"] = None
            elif (
                context.get("conversation_summary")
                and count_tokens(context["conversation_summary"]) > 256
            ):
                context["conversation_summary"] = trim_to_tokens(
                    context["conversation_summary"],
                    max(256, count_tokens(context["conversation_summary"]) - 1000),
                )
            else:
                raise ValueError(
                    "context_limit: 当前问题及必要上下文超过模型输入预算，请缩短问题或拆分发送。"
                )

    def build(self, checkpointer=None):
        g = StateGraph(OncallState)
        g.add_node("load_context", self.load_context)
        g.add_node("route_intent", self.route_intent)
        g.add_node("retrieve_knowledge", self.retrieve_knowledge)
        g.add_node("select_context", self.select_context)
        g.add_node("reason", self.reason)
        g.add_node("guard_tools", self.guard_tools)
        g.add_node("execute_tools", self.execute_tools)
        g.add_node("record_observations", self.record_observations)
        g.add_node("finalize", self.finalize)
        g.add_node("persist_result", self.persist_result)
        g.add_edge(START, "load_context")
        g.add_edge("load_context", "route_intent")
        g.add_conditional_edges(
            "route_intent",
            self.route_after_route,
            {"knowledge": "retrieve_knowledge", "select": "select_context", "clarify": "finalize"},
        )
        g.add_edge("retrieve_knowledge", "select_context")
        g.add_edge("select_context", "reason")
        g.add_conditional_edges(
            "reason", self.route_after_reason, {"tool": "guard_tools", "final": "finalize"}
        )
        g.add_conditional_edges(
            "guard_tools", self.route_after_guard, {"tool": "execute_tools", "final": "finalize"}
        )
        g.add_edge("execute_tools", "record_observations")
        g.add_edge("record_observations", "select_context")
        g.add_edge("finalize", "persist_result")
        g.add_edge("persist_result", END)
        return g.compile(checkpointer=checkpointer)

    async def load_context(self, state: OncallState) -> dict:
        deadline = datetime.now(UTC) + timedelta(seconds=get_settings().agent_run_timeout_seconds)
        self.tool_specs = await self.tools.list_tools()
        built = await self.context.build(
            UUID(state["conversation_id"]),
            UUID(state["project_id"]) if state.get("project_id") else None,
            UUID(state["incident_id"]) if state.get("incident_id") else None,
            channel=state.get("channel", "web"),
            user_message=state.get("user_message", ""),
            mode=state.get("mode", "chat"),
        )
        selected = built.get("incident_memory") or {}
        if selected.get("preferences"):
            self._emit("profile_selected", {"preferences": selected["preferences"]})
        if selected.get("procedures"):
            self._emit(
                "procedures_selected",
                {
                    "versions": [
                        {"id": item["procedure_id"], "version": item["procedure_version"]}
                        for item in selected["procedures"]
                    ],
                },
            )
        tool_budget, loop_budget = BUDGETS.get(state.get("mode", "chat"), BUDGETS["chat"])
        # A LangGraph thread is durable across turns, but tool/loop budgets are
        # per AgentRun. Never inherit transient counters from the previous checkpoint.
        return {
            **built,
            "tool_calls_used": 0,
            "tool_budget": tool_budget,
            "tool_calls_left": tool_budget,
            "reason_loops": 0,
            "reason_loop_budget": loop_budget,
            "reason_steps_left": loop_budget,
            "called_tools": [],
            "pending_calls": [],
            "deadline_at": deadline.isoformat(),
            "trigger": state.get("trigger") or state.get("channel", "web"),
            "trigger_id": state.get("trigger_id"),
            "knowledge_refs": [],
            "knowledge_hits": [],
            "retrieved_citations": [],
            "used_citations": [],
            "citation_status": "none",
            "knowledge_status": "skipped",
            "knowledge_error": None,
            "allowed_tools": [],
            "tool_plan": [],
            "answer_sources": [],
            "pending_tool": None,
            "current_tool_result": None,
            "decision": {},
            "diagnosis": None,
            "final_response": None,
            "exhausted": False,
            "stop_reason": None,
            "answer_status": None,
        }

    async def route_intent(self, state: OncallState) -> dict:
        current = str(state.get("user_message", ""))
        route = classify_intent(
            current,
            project_id=state.get("project_id"),
            incident_id=state.get("incident_id"),
            mode=state.get("mode", "chat"),
        )
        if route.get("intent") == "active_alerts":
            route["allowed_tools"] = ["query_active_alerts"]
        elif route.get("intent") == "database_connections":
            route["allowed_tools"] = ["query_database_health"]
        elif route.get("intent") == "project_metrics_overview":
            route["allowed_tools"] = ["query_current_metrics", "query_runtime_resources"]
        elif route.get("requires_realtime"):
            route["allowed_tools"] = [x["name"] for x in self.tool_specs]
        elif route.get("requires_knowledge"):
            route["allowed_tools"] = ["search_knowledge"]
        else:
            route["allowed_tools"] = []
        self._emit(
            "intent_routed",
            {
                "intent": route.get("intent"),
                "confidence": route.get("route_confidence"),
                "reason": route.get("route_reason"),
            },
        )
        if route.get("intent") == "clarification":
            route["decision"] = {
                "action": "final",
                "rationale": route.get("route_reason", ""),
                "answer": route.get("clarification_question"),
            }
        return route

    def route_after_route(self, state: OncallState) -> str:
        if state.get("intent") == "clarification":
            return "clarify"
        return "knowledge" if state.get("requires_knowledge") else "select"

    async def select_context(self, state: OncallState) -> dict:
        """Select workspace evidence for the next model call; no LLM call here."""
        return _select_workspace_items(state)

    async def retrieve_knowledge(self, state: OncallState) -> dict:
        query = build_knowledge_query(state)
        if not query:
            return {"knowledge_status": "skipped"}
        ctx = ToolExecutionContext(
            project_id=UUID(state["project_id"]) if state.get("project_id") else None,
            incident_id=UUID(state["incident_id"]) if state.get("incident_id") else None,
            agent_run_id=UUID(state["run_id"]),
        )
        self._emit("knowledge_started", {"query": query[:200]})
        try:
            remaining = self._remaining_seconds(state)
            if remaining is not None and remaining <= 0:
                raise TimeoutError("agent run deadline exceeded before knowledge retrieval")
            timeout = 15.0 if remaining is None else max(0.1, min(15.0, remaining))
            result = await self.tools.execute(
                "search_knowledge", {"query": query, "top_k": 5}, ctx, timeout=timeout
            )
            dumped = result.model_dump(mode="json")
            raw_hits = dumped.get("data")
            hits: list[dict[str, Any]] = raw_hits if isinstance(raw_hits, list) else []
            refs = _merge_citations([], hits[:5])
            self._emit(
                "knowledge_finished",
                {
                    "ok": bool(dumped.get("ok")),
                    "count": len(hits),
                    "summary": dumped.get("summary", ""),
                },
            )
            key = "search_knowledge:" + __import__("json").dumps(
                {"query": query, "top_k": 5}, sort_keys=True, ensure_ascii=False
            )
            return {
                "knowledge_query": query,
                "knowledge_status": "hit"
                if hits
                else ("unavailable" if not dumped.get("ok") else "empty"),
                "knowledge_error": str(dumped.get("summary") or "知识库检索不可用")
                if not dumped.get("ok")
                else None,
                "knowledge_hits": hits,
                "knowledge_refs": refs,
                "retrieved_citations": refs,
                "called_tools": [key],
                "answer_sources": [{"type": "knowledge", "count": len(hits)}],
            }
        except Exception as exc:
            self._emit("knowledge_finished", {"ok": False, "count": 0, "error": str(exc)[:300]})
            return {
                "knowledge_query": query,
                "knowledge_status": "unavailable",
                "knowledge_error": "知识库检索不可用",
                "knowledge_hits": [],
                "knowledge_refs": [],
                "answer_sources": [{"type": "knowledge", "count": 0, "error": str(exc)[:300]}],
            }

    async def reason(self, state: OncallState) -> dict:
        loops = state.get("reason_loops", 0) + 1
        if state.get("mode") == "investigate" and self._matched_sql_sample(state):
            return {"stop_reason": "goal_met", "decision": {"action": "final"}}
        remaining = self._remaining_seconds(state)
        if remaining is not None and remaining <= 0:
            return {
                "reason_loops": loops,
                "reason_steps_left": 0,
                "exhausted": True,
                "stop_reason": "deadline",
                "decision": {"action": "final", "rationale": "run deadline exceeded"},
            }
        if loops > state.get("reason_loop_budget", 4):
            return {
                "reason_loops": loops,
                "reason_steps_left": 0,
                "exhausted": True,
                "stop_reason": "reason_budget",
                "decision": {"action": "final", "rationale": "budget exhausted", "answer": None},
            }
        if state.get("intent") == "database_connections":
            evidence = next(
                (
                    item for item in reversed(state.get("evidence") or [])
                    if item.get("source_tool") == "query_database_health"
                ),
                None,
            )
            if evidence is None:
                decision = {
                    "action": "tool",
                    "tool_name": "query_database_health",
                    "tool_args": {"checks": ["connections"]},
                    "rationale": "读取当前项目的 PostgreSQL 连接数据",
                }
            else:
                signals = (evidence.get("data") or {}).get("signals") or {}
                count = signals.get("db.connections.active")
                maximum = signals.get("db.connections.max")
                usage = signals.get("db.connections.utilization_percent")
                answer = "暂时无法读取当前项目的 PostgreSQL 连接数据。"
                if evidence.get("ok") and all(value is not None for value in (count, maximum, usage)):
                    answer = f"当前 PostgreSQL 连接数为 **{count:g} / {maximum:g}**，连接使用率为 **{usage:g}%**。"
                decision = {"action": "final", "answer": answer}
            return {
                "reason_loops": loops,
                "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                "decision": decision,
            }
        if state.get("intent") == "project_metrics_overview":
            evidence = state.get("evidence") or []
            metric_evidence = next(
                (x for x in reversed(evidence) if x.get("source_tool") == "query_current_metrics"),
                None,
            )
            runtime_evidence = next(
                (x for x in reversed(evidence) if x.get("source_tool") == "query_runtime_resources"),
                None,
            )
            if metric_evidence is None:
                decision = {
                    "action": "tool",
                    "tool_name": "query_current_metrics",
                    "tool_args": {},
                    "rationale": "读取项目所有已配置 Prometheus 指标",
                }
            elif runtime_evidence is None:
                decision = {
                    "action": "tool",
                    "tool_name": "query_runtime_resources",
                    "tool_args": {
                        # cAdvisor already supplied CPU and memory; ask Docker only
                        # for inexpensive lifecycle state so a slow `stats` call
                        # cannot hide the metric summary.
                        "checks": ["status", "restarts", "oom"],
                        "top_n": 12,
                    },
                    "rationale": "补充查询 Collector 读取到的 Docker 容器状态",
                }
            else:
                answer = _metrics_overview_answer(
                    metric_evidence.get("data") or {}, runtime_evidence.get("data") or {}
                )
                decision = {"action": "final", "answer": answer}
            return {
                "reason_loops": loops,
                "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                "decision": decision,
            }
        if state.get("intent") == "active_alerts":
            if not any(
                key.startswith("query_active_alerts:") for key in state.get("called_tools", [])
            ):
                return {
                    "reason_loops": loops,
                    "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                    "decision": {
                        "action": "tool",
                        "tool_name": "query_active_alerts",
                        "tool_args": {},
                        "rationale": "先读取用户所有项目中未恢复的告警事件",
                    },
                }
            return {
                "reason_loops": loops,
                "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                "decision": {"action": "final", "answer": ""},
            }
        try:
            context = await self._prepare_context(state)
        except ValueError as exc:
            if "context_limit:" not in str(exc):
                raise
            return {
                "reason_loops": loops,
                "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                "exhausted": True,
                "stop_reason": "context_limit",
                "decision": {"action": "final", "answer": None, "rationale": str(exc)},
            }
        try:
            remaining = self._remaining_seconds(state)
            if remaining is None:
                decision = await self.model.decide(context)
            elif remaining <= 0:
                raise TimeoutError
            else:
                async with asyncio.timeout(remaining):
                    decision = await self.model.decide(context)
        except TimeoutError:
            return {
                "reason_loops": loops,
                "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
                "exhausted": True,
                "stop_reason": "deadline",
                "decision": {
                    "action": "final",
                    "answer": None,
                    "rationale": "model decision exceeded the run deadline",
                },
            }
        except ModelServiceError:
            if state.get("mode") != "investigate":
                raise
            logger.warning(
                "Diagnosis provider unavailable, delivering observed evidence", exc_info=True
            )
            return {
                "reason_loops": loops,
                "reason_steps_left": 0,
                "exhausted": True,
                "stop_reason": "model_error",
                "decision": {"action": "final"},
            }
        if decision.action == "final" and loops < state.get("reason_loop_budget", 4):
            if check := next_latency_check(state):
                decision = AgentDecision(
                    action="tool",
                    tool_name=check[0],
                    tool_args=check[1],
                    rationale="当前延迟调查仍有可用于定位的必要检查。",
                )
        decisions = list(state.get("decisions", []))
        evidence_ids = [
            str(item["evidence_id"])
            for item in (state.get("scratchpad") or [])[-5:]
            if item.get("evidence_id")
        ]
        decisions.append(
            {
                "decision_id": f"decision-{loops}",
                "kind": "model_action",
                "action": decision.action,
                "summary": (decision.rationale or decision.answer or "").strip()[:300],
                "evidence_ids": evidence_ids,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "reason_loops": loops,
            "reason_steps_left": max(0, state.get("reason_loop_budget", 4) - loops),
            "decisions": decisions[-40:],
            "workspace_revision": state.get("workspace_revision", 0) + 1,
            "decision": decision.model_dump(mode="json"),
        }

    def route_after_reason(self, state: OncallState) -> str:
        return "tool" if state.get("decision", {}).get("action") == "tool" else "final"

    async def guard_tools(self, state: OncallState) -> dict:
        d = state.get("decision", {})
        name = d.get("tool_name")
        args = d.get("tool_args") or {}
        remaining = self._remaining_seconds(state)
        if remaining is not None and remaining <= 0:
            return {
                "pending_tool": None,
                "pending_calls": [],
                "decision": {"action": "final", "answer": None},
                "exhausted": True,
                "stop_reason": "deadline",
            }
        allowed = set(state.get("allowed_tools") or [])
        if name not in ALLOWED_TOOLS or name not in allowed:
            return {
                "pending_tool": None,
                "pending_calls": [],
                "decision": {"action": "final", "answer": f"工具 {name} 未授权。"},
                "exhausted": True,
                "stop_reason": "tool_not_allowed",
            }
        call_key = f"{name}:{__import__('json').dumps(args, sort_keys=True, ensure_ascii=False)}"
        if call_key in state.get("called_tools", []):
            return {
                "pending_tool": None,
                "pending_calls": [],
                "decision": {"action": "final", "answer": "没有获得新的证据；停止重复工具调用。"},
                "exhausted": True,
                "stop_reason": "no_progress",
            }
        if state.get("tool_calls_used", 0) >= state.get("tool_budget", 5):
            return {
                "pending_tool": None,
                "pending_calls": [],
                "decision": {"action": "final", "answer": None},
                "exhausted": True,
                "stop_reason": "tool_budget",
            }
        todo_id = hashlib.sha256(call_key.encode("utf-8")).hexdigest()[:16]
        pending = {
            "name": name,
            "args": args,
            "call_key": call_key,
            "todo_id": todo_id,
            "call_id": f"{state.get('run_id', 'local')}:{todo_id}",
        }
        requested_attribution = any(
            d.get(field) is not None
            for field in ("procedure_id", "procedure_version", "procedure_step_id")
        )
        if requested_attribution and state.get("incident_id"):
            procedure_id = str(d.get("procedure_id") or "")
            procedure_version = d.get("procedure_version")
            step_id = d.get("procedure_step_id")
            match = next(
                (
                    procedure
                    for procedure in (state.get("incident_memory") or {}).get("procedures", [])
                    if str(procedure.get("procedure_id")) == procedure_id
                    and type(procedure.get("procedure_version")) is int
                    and procedure.get("procedure_version") == procedure_version
                ),
                None,
            )
            step = next(
                (
                    step
                    for index, step in enumerate((match or {}).get("steps", []), 1)
                    if (step.get("step_id") or f"step_{index}") == step_id
                    and step.get("tool") == name
                ),
                None,
            )
            try:
                parsed_id = UUID(procedure_id)
            except (TypeError, ValueError):
                parsed_id = None
            if (
                parsed_id
                and type(procedure_version) is int
                and procedure_version >= 1
                and isinstance(step_id, str)
                and step is not None
            ):
                pending.update(
                    procedure_id=str(parsed_id),
                    procedure_version=procedure_version,
                    procedure_step_id=step_id,
                )
            else:
                self._emit(
                    "procedure_attribution_rejected",
                    {"tool_name": name, "procedure_id": procedure_id[:80]},
                )
        todos = list(state.get("todos", []))
        todos = [item for item in todos if item.get("todo_id") != todo_id]
        todos.append(
            {
                "todo_id": todo_id,
                "kind": "tool_check",
                "tool": name,
                "summary": str(d.get("rationale") or "检查现场证据")[:300],
                "status": "running",
                "evidence_ids": [],
            }
        )
        return {
            "pending_tool": pending,
            "pending_calls": [pending],
            "todos": todos[-30:],
            "workspace_revision": state.get("workspace_revision", 0) + 1,
        }

    def route_after_guard(self, state: OncallState) -> str:
        return "tool" if state.get("pending_tool") else "final"

    async def execute_tools(self, state: OncallState) -> dict:
        p = state.get("pending_tool")
        if p is None:
            return {
                "stop_reason": "tool_plan_missing",
                "exhausted": True,
                "current_tool_result": ToolResult(
                    ok=False,
                    summary="本轮没有可执行的工具计划",
                    error_code="TOOL_PLAN_MISSING",
                ).model_dump(mode="json"),
            }
        remaining = self._remaining_seconds(state)
        if remaining is not None and remaining <= 0:
            return {
                "current_tool_result": ToolResult(
                    ok=False,
                    summary="本轮诊断已超过运行时限，未执行该检查",
                    error_code="DEADLINE_EXCEEDED",
                ).model_dump(mode="json"),
                "stop_reason": "deadline",
                "exhausted": True,
            }
        timeout = 15.0 if remaining is None else max(0.1, min(15.0, remaining))
        ctx = ToolExecutionContext(
            project_id=UUID(state["project_id"]) if state.get("project_id") else None,
            incident_id=UUID(state["incident_id"]) if state.get("incident_id") else None,
            agent_run_id=UUID(state["run_id"]),
            procedure_id=UUID(p["procedure_id"]) if p.get("procedure_id") else None,
            procedure_version=p.get("procedure_version"),
            procedure_step_id=p.get("procedure_step_id"),
        )
        self._emit("tool_started", {"tool_name": p["name"], "tool_args": p.get("args") or {}})
        try:
            result = await self.tools.execute(p["name"], p["args"], ctx, timeout=timeout)
        except Exception as exc:
            logger.warning(
                "tool dispatch raised; degrading to failed result",
                extra={"tool_name": p["name"]},
                exc_info=exc,
            )
            self._emit(
                "tool_finished",
                {"tool_name": p["name"], "ok": False, "error": redact_text(str(exc))[:500]},
            )
            failed = ToolResult(
                ok=False,
                summary="工具调用内部错误",
                error_code="INTERNAL_ERROR",
                data={"error": redact_text(str(exc))},
            ).model_dump(mode="json")
            return {
                "current_tool_result": failed,
                "tool_calls_used": (used := state.get("tool_calls_used", 0) + 1),
                "tool_calls_left": max(0, state.get("tool_budget", 5) - used),
                "called_tools": [*state.get("called_tools", []), p["call_key"]],
            }
        dumped = result.model_dump(mode="json")
        self._emit(
            "tool_finished",
            {
                "tool_name": p["name"],
                "ok": bool(dumped.get("ok")),
                "summary": dumped.get("summary", ""),
            },
        )
        return {
            "current_tool_result": dumped,
            "tool_calls_used": (used := state.get("tool_calls_used", 0) + 1),
            "tool_calls_left": max(0, state.get("tool_budget", 5) - used),
            "called_tools": [*state.get("called_tools", []), p["call_key"]],
        }

    @staticmethod
    def _parse_observed_at(value):
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value)
                return (
                    parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
                )
            except ValueError:
                pass
        return datetime.now(UTC)

    async def record_observations(self, state: OncallState) -> dict:
        p = state.get("pending_tool") or {}
        r = state.get("current_tool_result") or {}
        evidence = list(state.get("evidence", []))
        refs = list(state.get("knowledge_refs", []))
        sources = list(state.get("answer_sources", []))
        scratchpad = list(state.get("scratchpad", []))
        todos = list(state.get("todos", []))
        note_ids: list[str] = []
        observed_at = r.get("observed_at") or datetime.now(UTC).isoformat()
        if p.get("name") == "search_knowledge":
            if r.get("ok") and isinstance(r.get("data"), list):
                refs = _merge_citations(refs, r["data"][:5])
                if r["data"]:
                    self._emit(
                        "rag_retrieved",
                        {
                            "count": len(r["data"]),
                            "top": [
                                {
                                    "title": x.get("title", ""),
                                    "score": x.get("rerank_score", x.get("rrf_score")),
                                }
                                for x in r["data"][:5]
                            ],
                        },
                    )
            chunks = [
                str(item.get("chunk_id") or item.get("document_id"))
                for item in refs[-5:]
                if item.get("chunk_id") or item.get("document_id")
            ]
            note_ids = chunks
            scratchpad.append(
                {
                    "note_id": f"rag-{hashlib.sha256(str(p.get('call_key', '')).encode()).hexdigest()[:16]}",
                    "kind": "knowledge_retrieval",
                    "summary": r.get(
                        "summary", "知识库检索完成" if r.get("ok") else "知识库检索失败"
                    ),
                    "evidence_ids": [],
                    "source_refs": chunks,
                    "status": "observed" if r.get("ok") else "failed",
                    "observed_at": observed_at,
                }
            )
        elif r:
            sources.append(
                {
                    "type": "tool",
                    "tool_name": p.get("name", "unknown"),
                    "ok": bool(r.get("ok")),
                    "observed_at": r.get("observed_at"),
                }
            )
            item = EvidenceItem(
                type="tool_observation",
                source_tool=p.get("name", "unknown"),
                observed_at=self._parse_observed_at(r.get("observed_at")),
                summary=r.get("summary", ""),
                data=r.get("data"),
                source_ref=r.get("source_ref"),
            ).model_dump(mode="json")
            item["ok"] = bool(r.get("ok"))
            item["error_code"] = r.get("error_code")
            item["call_id"] = p.get("call_id")
            item["truncated"] = bool(r.get("truncated"))
            if (
                state.get("incident_id")
                and state.get("intent") != "active_alerts"
                and await self._incident_alive(state["incident_id"])
            ):
                try:
                    stored = IncidentEvidence(
                        incident_id=UUID(state["incident_id"]),
                        type="tool_observation",
                        source=p.get("name", "unknown"),
                        summary=r.get("summary", ""),
                        data={
                            "ok": bool(r.get("ok")),
                            "error_code": r.get("error_code"),
                            "coverage": r.get("coverage"),
                            "call_id": p.get("call_id"),
                            "tool_args": redact_text(
                                json.dumps(p.get("args") or {}, ensure_ascii=False)
                            ),
                            "truncated": bool(r.get("truncated")),
                            "result": r.get("data") or {},
                        },
                        raw_ref=r.get("source_ref"),
                    )
                    self.session.add(stored)
                    await self.session.flush()
                    item["evidence_id"] = str(stored.id)
                    await self.session.commit()
                except Exception:
                    await self.session.rollback()
            evidence.append(item)
            note_ids = [item["evidence_id"]] if item.get("evidence_id") else []
            scratchpad.append(
                {
                    "note_id": item.get("evidence_id")
                    or f"tool-{hashlib.sha256(str(p.get('call_key', '')).encode()).hexdigest()[:16]}",
                    "kind": "tool_observation",
                    "tool": p.get("name", "unknown"),
                    "summary": item.get("summary", ""),
                    "evidence_ids": note_ids,
                    "status": "observed" if r.get("ok") else "failed",
                    "observed_at": observed_at,
                }
            )

        if p.get("todo_id"):
            for todo in todos:
                if todo.get("todo_id") == p["todo_id"]:
                    todo["status"] = "done" if r.get("ok") else "failed"
                    todo["evidence_ids"] = note_ids
                    todo["finished_at"] = observed_at
                    if not r.get("ok"):
                        todo["result"] = str(r.get("summary") or r.get("error_code") or "工具失败")[
                            :300
                        ]
                    break
        return {
            "evidence": evidence,
            "knowledge_refs": refs,
            "retrieved_citations": refs,
            "answer_sources": sources,
            "selected_knowledge_refs": [
                str(item.get("chunk_id") or item.get("document_id"))
                for item in refs
                if item.get("chunk_id") or item.get("document_id")
            ],
            "scratchpad": scratchpad[-40:],
            "todos": todos[-30:],
            "workspace_revision": state.get("workspace_revision", 0) + (1 if p else 0),
            "pending_tool": None,
            "pending_calls": [],
            "current_tool_result": None,
        }

    async def _incident_alive(self, incident_id: str | None) -> bool:
        if not incident_id:
            return False
        try:
            return (
                await self.session.scalar(
                    select(Incident.id).where(
                        Incident.id == UUID(incident_id), Incident.resolved_at.is_(None)
                    )
                )
                is not None
            )
        except Exception:
            logger.warning(
                "incident_alive check failed", extra={"incident_id": incident_id}, exc_info=True
            )
            return False

    @staticmethod
    def _matched_sql_sample(state: OncallState) -> dict | None:
        incident = state.get("incident_context") or {}
        metric = str(incident.get("anomaly_type") or "").casefold()
        if not any(token in metric for token in ("latency", "p95", "p99")):
            return None
        observations = [item for item in state.get("evidence", []) if isinstance(item, dict)]
        if not any(
            item.get("type") in ("alertmanager", "alertmanager_reopened") for item in observations
        ):
            return None
        return correlated_sql_sample(
            observations, str(incident.get("resource_key") or ""), state.get("fault_window") or {}
        )

    async def finalize(self, state: OncallState) -> dict:
        d = state.get("decision", {})
        mode = state.get("mode", "chat")
        if mode == "investigate":
            observations = [item for item in state.get("evidence", []) if isinstance(item, dict)]
            has_alert = any(
                item.get("type") in ("alertmanager", "alertmanager_reopened")
                for item in observations
            )
            checks = {
                item.get("source_tool"): item
                for item in observations
                if item.get("type") == "tool_observation"
            }
            known = any(item.get("ok") is True for item in checks.values())
            unavailable = {
                "LOG_UNAVAILABLE",
                "LOG_SOURCE_REQUIRED",
                "LOG_WINDOW_UNAVAILABLE",
                "METRICS_UNAVAILABLE",
                "NO_METRIC_SAMPLES",
            }
            stop_reason = state.get("stop_reason")
            incident = state.get("incident_context") or {}
            metric = str(incident.get("anomaly_type") or "")
            is_latency = any(token in metric.casefold() for token in ("latency", "p95", "p99"))
            matched_sample = self._matched_sql_sample(state) if is_latency else None
            if matched_sample:
                stop_reason = "goal_met"
            if not stop_reason:
                historical = checks.get("query_metric_history", {})
                values = (historical.get("data") or {}).get("series", [])
                verified = (
                    has_alert
                    and historical.get("ok")
                    and metric in SUPPORTED_SIGNALS
                    and any(
                        item.get("metric") == metric
                        and any(
                            int(row.get("sample_count", 0)) > 0
                            or row.get("values")
                            for row in item.get("result", [])
                        )
                        for item in values
                    )
                )
                if verified and not is_latency:
                    stop_reason = "goal_met"
                elif all(
                    checks.get(tool, {}).get("error_code") in unavailable
                    for tool in ("query_metric_history", "search_logs", "search_slow_sql_logs")
                ):
                    stop_reason = "no_evidence_path"
                else:
                    stop_reason = "model_final"
            answer_status = (
                "complete"
                if stop_reason == "goal_met"
                else "partial"
                if has_alert or known
                else "insufficient"
            )
            diagnosis = d.get("diagnosis")
            if not diagnosis:
                summaries = [
                    x.get("summary", "") for x in state.get("evidence", []) if x.get("summary")
                ]
                diagnosis = DiagnosisReport(
                    summary="调查结束，现有证据可供进一步排查",
                    severity=(state.get("incident_context") or {}).get("severity", "warning"),
                    affected_service=(state.get("incident_context") or {}).get("project_name"),
                    symptoms=[(state.get("incident_context") or {}).get("summary", "")],
                    evidence=summaries[-8:],
                    root_cause="当前证据不足以确认唯一根因。",
                    confidence=0.0,
                    remediation=["根据已收集 Evidence 继续人工排查", "必要时重新触发告警调查"],
                    verification=["确认触发指标越过恢复阈值并连续满足恢复次数"],
                    risks=["不要在根因未确认时执行破坏性操作"],
                    knowledge_refs=state.get("knowledge_refs", []),
                    unknowns=["唯一根因未确认"],
                ).model_dump(mode="json")
            report = DiagnosisReport.model_validate(diagnosis)
            preferences = (state.get("incident_memory") or {}).get("preferences", {})
            if matched_sample:
                request_id = matched_sample["request_id"]
                total = matched_sample["request_ms"]
                sql = matched_sample["sql_ms"]
                ratio = sql / total
                if preferences.get("report_language") == "en":
                    report.root_cause = f"Request {request_id} took {total:g} ms. One synchronous SQL call took {sql:g} ms ({ratio:.1%} of that request)."
                    report.unknowns = [
                        "This sample does not establish the cause of route-wide latency."
                    ]
                else:
                    report.root_cause = f"请求 {request_id} 总耗时 {total:g} ms，其中一条同步 SQL 耗时 {sql:g} ms，占该请求的 {ratio:.1%}。"
                    report.unknowns = ["这笔样本不足以解释整条路由的延迟分布。"]
                report.evidence.extend(f"Evidence {ref}" for ref in matched_sample["evidence_ids"])
            text = self.render_diagnosis(report, preferences)
            stop_labels = {
                "reason_budget": "达到模型决策次数上限",
                "tool_budget": "达到工具尝试次数上限",
                "no_progress": "本轮拟执行的检查已做过",
                "tool_not_allowed": "拟执行的检查超出当前工具权限",
                "context_limit": "本轮必要上下文超过模型硬上限，未继续发起模型调用",
                "deadline": "达到本轮运行时限",
                "no_evidence_path": "已检查的指标、日志和慢 SQL 来源均未提供可用证据",
                "model_error": "大模型暂不可用，已保留本轮实际观测",
            }
            if reason := stop_labels.get(stop_reason):
                text += f"\n\n**本轮停止原因**：{reason}。"
            if state.get("knowledge_status") == "unavailable":
                text += f"\n\n> ⚠️ {state.get('knowledge_error') or '知识库检索不可用'} 本报告未引用知识库。"
            self._emit(
                "diagnosis_ready",
                {
                    "severity": report.severity.value,
                    "confidence": report.confidence,
                    "root_cause": report.root_cause,
                },
            )
            return {
                "diagnosis": report.model_dump(mode="json"),
                "final_response": text,
                "stop_reason": stop_reason,
                "answer_status": answer_status,
                **_citation_metadata(
                    {**state, "diagnosis": report.model_dump(mode="json"), "final_response": text}
                ),
            }
        answer = d.get("answer")
        if not answer:
            if state.get("stop_reason") == "context_limit":
                answer = "当前问题和必须保留的上下文超过模型输入上限。请缩短问题，或拆成较小的排查范围后重试。"
            elif (remaining := self._remaining_seconds(state)) is not None and remaining <= 0:
                answer = self.fallback_chat(state)
                state = {**state, "stop_reason": "deadline"}
            else:
                try:
                    context = await self._prepare_context(state)
                    remaining = self._remaining_seconds(state)
                    if remaining is None:
                        answer = await self.model.stream_answer(
                            context, on_token=lambda t: self._emit("token", {"content": t})
                        )
                    elif remaining <= 0:
                        answer = self.fallback_chat(state)
                        state = {**state, "stop_reason": "deadline"}
                    else:
                        async with asyncio.timeout(remaining):
                            answer = await self.model.stream_answer(
                                context, on_token=lambda t: self._emit("token", {"content": t})
                            )
                except TimeoutError:
                    answer = self.fallback_chat(state)
                    state = {**state, "stop_reason": "deadline"}
        answer = answer or self.fallback_chat(state)
        if state.get("intent") == "active_alerts":
            answer = localize_alert_answer(answer)
        if state.get("knowledge_status") == "unavailable":
            answer += f"\n\n> ⚠️ {state.get('knowledge_error') or '知识库检索不可用'} 本次回答未引用知识库。"
        return {
            "final_response": answer,
            "stop_reason": state.get("stop_reason"),
            **_citation_metadata({**state, "final_response": answer}),
        }

    @staticmethod
    def fallback_chat(state: OncallState) -> str:
        ev = "\n".join(f"- {x.get('summary', '')}" for x in state.get("evidence", [])[-5:])
        return "当前可用信息：\n" + (ev or "- 没有获得足够的工具/知识库证据。")

    @staticmethod
    def render_diagnosis(r: DiagnosisReport, preferences: dict | None = None) -> str:
        preferences = preferences or {}
        english = preferences.get("report_language") == "en"

        def bullets(xs):
            return "\n".join(f"- {x}" for x in xs) if xs else ("- None" if english else "- 无")

        refs = [
            f"[{x.citation_id or 'KB'}] {x.title or x.document_id} (score={x.score:.3f})"
            if x.score is not None
            else f"[{x.citation_id or 'KB'}] {x.title or x.document_id}"
            for x in r.knowledge_refs
        ]
        if english:
            sections = [
                ("Summary", r.summary),
                ("Evidence", bullets(r.evidence)),
                ("Diagnosis", r.root_cause),
                ("Symptoms", bullets(r.symptoms)),
                ("Recommended checks", bullets(r.remediation)),
                ("Risks", bullets(r.risks)),
                ("Verification", bullets(r.verification)),
                ("References", bullets(refs)),
                ("Open questions", bullets(r.unknowns)),
            ]
            if preferences.get("report_order") == "evidence_first":
                sections[0], sections[1] = sections[1], sections[0]
            body = "\n\n".join(f"### {title}\n{value}" for title, value in sections)
            return (
                f"## Incident report\n\n**Severity**: {r.severity.value}\n"
                f"**Affected service**: {r.affected_service or 'Unknown'}\n\n{body}"
            )
        service = r.affected_service or "未绑定服务名"
        return f"""## Incident 监测报告\n\n**级别**：{severity_label(r.severity.value)}  \n**影响服务**：{service}\n\n### 故障概况\n{r.summary}\n\n### 症状\n{bullets(r.symptoms)}\n\n### 关键证据\n{bullets(r.evidence)}\n\n### 根因判断\n{r.root_cause}\n\n**置信度**：{r.confidence:.0%}\n\n### 建议处理步骤\n{bullets(r.remediation)}\n\n### 风险\n{bullets(r.risks)}\n\n### 处理后验证\n{bullets(r.verification)}\n\n### 知识库依据\n{bullets(refs)}\n\n### 尚不确定\n{bullets(r.unknowns)}"""

    async def persist_result(self, state: OncallState) -> dict:
        run = await self.session.scalar(
            select(AgentRun)
            .where(AgentRun.id == UUID(state["run_id"]))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not run or run.status == "completed":
            return {}
        conversation_id = UUID(state["conversation_id"])
        await ConversationService(self.session).add_message(
            conversation_id,
            "assistant",
            state.get("final_response") or "",
            channel="agent",
            metadata={
                "agent_run_id": state["run_id"],
                "incident_id": state.get("incident_id"),
                "mode": state.get("mode"),
                "intent": state.get("intent"),
                "knowledge_status": state.get("knowledge_status"),
                "answer_sources": state.get("answer_sources", []),
                "knowledge_query": state.get("knowledge_query"),
                **_citation_metadata(state),
            },
            commit=False,
        )
        if state.get("diagnosis") and state.get("incident_id"):
            incident_id = UUID(state["incident_id"])
            incident = await self.session.get(Incident, incident_id)
            rep = DiagnosisReport.model_validate(state["diagnosis"])
            self.session.add(
                Diagnosis(
                    incident_id=incident_id,
                    agent_run_id=run.id,
                    structured_json=rep.model_dump(mode="json"),
                    confidence=rep.confidence,
                )
            )
            self.session.add(
                Notification(
                    incident_id=incident_id,
                    channel="feishu",
                    target="default",
                    payload={
                        "kind": "diagnosis",
                        "incident_id": str(incident_id),
                        "conversation_id": str(conversation_id),
                        "severity": rep.severity.value,
                        "text": state.get("final_response") or "",
                        "force_delivery": bool(state.get("force_notification")),
                    },
                    status="pending",
                    dedupe_key=f"incident:{incident_id}:diagnosis:{run.id}",
                )
            )
            if incident and incident.resolved_at is None:
                incident.status = "diagnosed"
                incident.last_investigated_at = datetime.now().astimezone()
        run.usage = {
            **(run.usage or {}),
            "intent": state.get("intent"),
            "route_confidence": state.get("route_confidence"),
            "route_reason": state.get("route_reason"),
            "knowledge_status": state.get("knowledge_status"),
            "knowledge_refs": state.get("knowledge_refs", [])[:5],
            "answer_sources": state.get("answer_sources", []),
            "stop_reason": state.get("stop_reason"),
            "answer_status": state.get("answer_status"),
            "tool_calls_used": state.get("tool_calls_used"),
            "reason_loops": state.get("reason_loops"),
        }
        run.status = "completed"
        run.finished_at = datetime.now().astimezone()
        await self.session.commit()
        return {}

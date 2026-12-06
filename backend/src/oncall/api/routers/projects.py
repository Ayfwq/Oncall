from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.api.deps import current_user
from oncall.api.shared import _project_runtime_payload, _uuid
from oncall.application.dtos import (
    LogSourceDTO,
    MetricsApplyDTO,
    MetricsDiscoverDTO,
    MetricsSourceDTO,
    ProjectCreateDTO,
    ProjectRuntimeConfig,
    PythonProjectOnboardDTO,
)
from oncall.application.project_service import ProjectService
from oncall.application.server_service import MonitoredServerService, to_dto
from oncall.infrastructure.db.models import MonitoredServer
from oncall.infrastructure.db.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/projects")
async def list_projects(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    rows = await ProjectService(db).list(user.id)
    server_ids = {x.server_id for x in rows if x.server_id}
    servers = (
        {
            x.id: x
            for x in (
                await db.scalars(select(MonitoredServer).where(MonitoredServer.id.in_(server_ids)))
            ).all()
        }
        if server_ids
        else {}
    )
    return [
        {
            "id": str(x.id),
            "server_id": str(x.server_id) if x.server_id else None,
            "server_name": servers[x.server_id].name if x.server_id in servers else None,
            "name": x.name,
            "description": x.description,
            "environment": x.environment,
            "enabled": x.enabled,
            "poll_interval": x.poll_interval,
            "updated_at": x.updated_at,
        }
        for x in rows
    ]


@router.post("/api/projects")
async def create_project(
    dto: ProjectCreateDTO, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    try:
        p = await ProjectService(db).create(user.id, dto)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"id": str(p.id), "name": p.name}


@router.post("/api/projects/onboard/python")
async def onboard_python_project(
    dto: PythonProjectOnboardDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Create a remote Python project linked to a tested server."""
    try:
        p = await ProjectService(db).create_python(user.id, dto)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"id": str(p.id), "name": p.name, "environment": p.environment, "enabled": p.enabled}


@router.post("/api/projects/onboard/python/test")
async def test_python_project_draft(
    dto: PythonProjectOnboardDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Dry-run all three remote observation paths before a project is saved."""
    from uuid import uuid4

    from oncall.monitoring.probe import ProjectProbe

    server = await MonitoredServerService(db).get(dto.server_id, user.id)
    if server is None:
        raise HTTPException(404, "selected server was not found")
    project_id = uuid4()
    server_dto = to_dto(server)
    server_dto.collector_token = MonitoredServerService(db).collector_token(server)
    try:
        database = (
            ProjectService.database_profile_from_url(dto.database_url)
            if dto.database_url
            else None
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    config = ProjectRuntimeConfig(
        id=project_id,
        user_id=user.id,
        server_id=server.id,
        server=server_dto,
        name=dto.name,
        description=dto.description,
        environment="production",
        enabled=False,
        poll_interval=dto.poll_interval,
        metrics_sources=[MetricsSourceDTO(name="app", url=dto.metrics_url, enabled=True)],
        log_sources=[
            LogSourceDTO(
                path="docker://auto",
                parser_config={
                    "target_urls": [dto.metrics_url],
                    "compose_project": dto.compose_project,
                    "services": dto.compose_services,
                },
                enabled=True,
            )
        ],
        database_profiles=[database] if database else [],
    )
    snap = await ProjectProbe().run(project_id, config)
    required = ("server", "prometheus")
    checks = [
        {
            "key": key,
            "ok": bool(snap.collector_status.get(key, {}).get("ok")),
            "error": snap.collector_status.get(key, {}).get("error"),
        }
        for key in required
    ]
    sources = (snap.resources.get("prometheus") or {}).get("sources") or []
    has_http_metrics = any(
        bool(x.get("http_request_metrics")) for x in sources if x.get("ok")
    )
    has_http_status = any(
        bool(x.get("http_status_metrics")) for x in sources if x.get("ok")
    )
    has_process_metrics = any(bool(x.get("process_metrics")) for x in sources if x.get("ok"))
    warnings = []
    container = (snap.resources.get("server") or {}).get("container") or {}
    container_capabilities = container.get("capabilities") or {}
    if checks[0]["ok"] and "host.disk.usage_percent" not in snap.signals:
        warnings.append("Node Exporter 没有提供可识别的主机文件系统用量，主机磁盘指标暂不可用。")
    if container.get("ok") and dto.compose_project not in container.get("compose_projects", []):
        warnings.append(
            "cAdvisor 没有返回该 Compose 项目的容器 CPU 或内存样本。"
            "请核对 Compose 项目名、容器运行状态和 cAdvisor 的 Docker/containerd 挂载。"
        )
    found_services = set(container.get("compose_services", []))
    missing_services = sorted(set(dto.compose_services) - found_services)
    if container.get("ok") and missing_services:
        warnings.append(
            "cAdvisor 尚未返回这些 Compose 服务的容器指标："
            + ", ".join(missing_services)
            + "。请确认服务名填写正确且容器处于运行状态。"
        )
    if container.get("ok") and not container_capabilities.get("disk"):
        warnings.append(
            "cAdvisor 没有返回 Compose 容器各自的文件系统用量；主机磁盘可监控，容器磁盘用量暂不可用。"
        )
    if checks[-1]["ok"] and not has_http_metrics:
        warnings.append(
            "指标地址可访问，但没有识别到带路由和状态码的 HTTP 指标；请求率、错误率和延迟规则暂时没有有效数据。"
        )
    if checks[-1]["ok"] and has_http_metrics and not has_http_status:
        warnings.append(
            "检测到了请求数，但没有找到携带状态码的 HTTP Counter；5xx 错误率暂时无法计算。"
        )
    if checks[-1]["ok"] and not has_process_metrics:
        warnings.append(
            "指标地址可访问，但没有识别到 Python process_* 指标；进程 CPU、内存、文件数和运行时长暂时没有有效数据。"
        )
    has_http_latency = any(
        bool(x.get("http_latency_histogram")) for x in sources if x.get("ok")
    )
    if checks[-1]["ok"] and has_http_metrics and not has_http_latency:
        warnings.append(
            "检测到了请求数和状态码，但没有 HTTP 延迟直方图；P95/P99 不能由当前指标计算。"
        )
    observability = snap.resources.get("observability") or {}
    log_result = observability.get("logs") or {}
    database_result = observability.get("database") or {}
    checks.append({"key": "logs", "ok": bool(log_result.get("ok")), "error": log_result.get("error")})
    if dto.database_url:
        checks.append(
            {
                "key": "database",
                "ok": bool(database_result.get("ok")),
                "error": database_result.get("error"),
            }
        )
        database_capabilities = database_result.get("capabilities") or {}
        if not database_capabilities.get("slow_sql_logging"):
            warnings.append(
                "PostgreSQL 慢查询日志未启用；请设置 log_min_duration_statement（例如 500ms），并确认 PostgreSQL 日志可由 Docker Collector 读取。"
            )
    else:
        warnings.append("未配置 PostgreSQL；主机、容器、HTTP 和日志监控仍可使用，数据库指标跳过。")
    capabilities = {
        "host_metrics": "host.cpu.percent" in snap.signals,
        "host_disk": "host.disk.usage_percent" in snap.signals,
        "gpu_metrics": "host.gpu.available" in snap.signals,
        "container_metrics": bool(container.get("ok"))
        and dto.compose_project in container.get("compose_projects", []),
        "container_cpu": bool(container_capabilities.get("cpu")),
        "container_memory": bool(container_capabilities.get("memory")),
        "container_disk": bool(container_capabilities.get("disk")),
        "container_status": bool(dto.compose_project and dto.compose_services)
        and not missing_services,
        "http_metrics": has_http_metrics,
        "http_5xx": has_http_status,
        "http_latency": has_http_latency,
        "process_metrics": has_process_metrics,
        "docker_logs": bool(log_result.get("ok")),
        "database_health": bool(database_result.get("ok")) if dto.database_url else False,
        "database_configured": bool(dto.database_url),
        "slow_sql": bool((database_result.get("capabilities") or {}).get("slow_sql_logging"))
        if dto.database_url
        else False,
        "slow_sql_statistics": bool((database_result.get("capabilities") or {}).get("slow_sql"))
        if dto.database_url
        else False,
    }
    required_capabilities = [
        "host_metrics",
        "host_disk",
        "container_metrics",
        "container_cpu",
        "container_memory",
        "container_disk",
        "container_status",
        "http_metrics",
        "http_5xx",
        "http_latency",
        "docker_logs",
    ]
    if dto.database_url:
        required_capabilities.extend(["database_health", "slow_sql"])
    missing_capabilities = [key for key in required_capabilities if not capabilities[key]]
    return {
        "ok": all(x["ok"] for x in checks),
        "coverage_complete": not missing_capabilities,
        "missing_capabilities": missing_capabilities,
        "checks": checks,
        "capabilities": capabilities,
        "warnings": warnings,
        "signals": snap.signals,
        "collector_status": snap.collector_status,
    }


@router.put("/api/projects/{pid}")
async def update_project(
    pid: str,
    dto: ProjectCreateDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    try:
        p = await ProjectService(db).update(_uuid(pid), user.id, dto)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not p:
        raise HTTPException(404, "not found")
    return {"id": str(p.id), "name": p.name}


@router.get("/api/projects/{pid}")
async def project_detail(
    pid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    project = await ProjectService(db).get(_uuid(pid), user.id)
    if not project:
        raise HTTPException(404, "not found")
    cfg = await ProjectService(db).runtime_config(project.id, include_disabled=True)
    return _project_runtime_payload(cfg)


@router.delete("/api/projects/{pid}")
async def delete_project(
    pid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    if not await ProjectService(db).delete(_uuid(pid), user.id):
        raise HTTPException(404, "not found")
    return {"ok": True}


@router.post("/api/projects/{pid}/test")
async def test_project(
    pid: str,
    payload: ProjectCreateDTO | None = None,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    from oncall.monitoring.probe import ProjectProbe

    project = await ProjectService(db).get(_uuid(pid), user.id)
    if not project:
        raise HTTPException(404, "not found")
    config = None
    if payload is not None:
        saved = await ProjectService(db).runtime_config(project.id, include_disabled=True)
        if payload.server_id != saved.server_id:
            raise HTTPException(400, "请先保存服务器绑定，再测试采集")
        draft = payload.model_copy(deep=True)
        saved_metrics_by_id = {x.id: x for x in saved.metrics_sources if x.id is not None}
        saved_metrics_by_name = {x.name: x for x in saved.metrics_sources}
        for source in draft.metrics_sources:
            if source.token is None:
                saved_metric = (
                    saved_metrics_by_id.get(source.id) if source.id is not None else None
                ) or saved_metrics_by_name.get(source.name)
                if saved_metric is not None:
                    source.token = saved_metric.token
        saved_databases_by_id = {x.id: x for x in saved.database_profiles if x.id is not None}
        saved_databases_by_key = {
            (x.host, x.port, x.database, x.username): x for x in saved.database_profiles
        }
        for profile in draft.database_profiles:
            if profile.password is None:
                saved_profile = (
                    saved_databases_by_id.get(profile.id) if profile.id is not None else None
                ) or saved_databases_by_key.get(
                    (profile.host, profile.port, profile.database, profile.username)
                )
                if saved_profile is not None:
                    profile.password = saved_profile.password
        config = ProjectRuntimeConfig(
            id=project.id, user_id=project.user_id, server=saved.server, **draft.model_dump()
        )
    try:
        snap = await asyncio.wait_for(
            ProjectProbe().run(
                project.id,
                config
                or await ProjectService(db).runtime_config(project.id, include_disabled=True),
            ),
            timeout=20,
        )
    except TimeoutError:
        raise HTTPException(504, "采集测试超过 20 秒，请检查 Collector、应用指标地址和数据库连接")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return snap.model_dump(mode="json")


@router.post("/api/projects/{pid}/metrics/discover")
async def discover_metrics(
    pid: str,
    dto: MetricsDiscoverDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Inspect a /metrics endpoint; Prometheus owns the alert policy."""
    project = await ProjectService(db).get(_uuid(pid), user.id)
    if not project:
        raise HTTPException(404, "not found")
    import base64

    from prometheus_client.parser import text_string_to_metric_families

    headers = {}
    if dto.auth_type == "bearer" and dto.token:
        headers["Authorization"] = f"Bearer {dto.token}"
    if dto.auth_type == "basic" and dto.token:
        headers["Authorization"] = "Basic " + base64.b64encode(dto.token.encode()).decode()
    try:
        async with httpx.AsyncClient(
            timeout=dto.scrape_timeout_ms / 1000, trust_env=False
        ) as client:
            response = await client.get(dto.url, headers=headers)
            response.raise_for_status()
        families = list(text_string_to_metric_families(response.text))
    except Exception as exc:
        raise HTTPException(502, f"Prometheus 指标地址读取失败：{exc}")
    names = [family.name for family in families]
    http_families = [
        family
        for family in families
        if family.name.startswith(("http_", "starlette_", "django_", "flask_"))
    ]
    route_labels = {dto.route_label, "handler", "route", "uri", "view", "path"}
    has_http_requests = any(
        family.type == "counter"
        and any(route_labels.intersection(sample.labels) for sample in family.samples)
        for family in http_families
    )
    has_http_status = any(
        family.type == "counter"
        and any(
            route_labels.intersection(sample.labels)
            and {"status", "status_code", "status_code_class"}.intersection(sample.labels)
            for sample in family.samples
        )
        for family in http_families
    )
    has_http_latency = any(
        family.type == "histogram"
        and any(sample.name.endswith("_bucket") and "le" in sample.labels for sample in family.samples)
        for family in http_families
    )
    warnings = []
    if not has_http_requests:
        warnings.append("没有发现带路由标签的 HTTP 请求计数器，请求量和 5xx 指标不会有样本。")
    elif not has_http_status:
        warnings.append("请求计数器没有状态码标签，无法计算 5xx 错误率。")
    if not has_http_latency:
        warnings.append("没有发现 HTTP 延迟直方图，无法计算 P95/P99。")
    return {
        "source": {
            "name": "app",
            "url": dto.url,
            "auth_type": dto.auth_type,
            "route_label": dto.route_label,
            "enabled": True,
        },
        "metrics": {
            "families": names,
            "count": len(names),
            "has_process_metrics": any(x.startswith("process_") for x in names),
            "has_http_metrics": bool(http_families),
            "http_request_metrics": has_http_requests,
            "http_5xx_metrics": has_http_status,
            "http_latency_histogram": has_http_latency,
            "p95_available": has_http_latency,
        },
        "warnings": warnings,
        "alert_policy": "prometheus-managed",
    }


@router.post("/api/projects/{pid}/metrics/apply")
async def apply_metrics(
    pid: str,
    dto: MetricsApplyDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Persist a discovered scrape source and let Prometheus reconcile rules."""
    project = await ProjectService(db).get(_uuid(pid), user.id)
    if not project:
        raise HTTPException(404, "not found")
    cfg = await ProjectService(db).runtime_config(project.id, include_disabled=True)
    added_sources = 0
    src_key = (dto.source.name.strip(), dto.source.url.strip())
    if src_key not in {(s.name, s.url) for s in cfg.metrics_sources}:
        cfg.metrics_sources.append(dto.source)
        added_sources += 1
    try:
        await ProjectService(db).update(project.id, user.id, cfg)
    except ValueError as e:
        raise HTTPException(400, f"配置校验失败：{e}")
    return {
        "ok": True,
        "added_metrics_sources": added_sources,
        "alert_policy": "prometheus-managed",
    }


@router.get("/api/projects/{pid}/snapshot")
async def latest_project_snapshot(
    pid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    project = await ProjectService(db).get(_uuid(pid), user.id)
    if not project:
        raise HTTPException(404, "not found")
    import math

    from oncall.integrations.prometheus_api import PrometheusClient, project_metric_promql

    try:
        client = PrometheusClient()
        config = await ProjectService(db).runtime_config(project.id)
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
        metric_scope = {"compose_project": compose_project, "compose_services": compose_services}
        targets = await client.query(f'up{{project_id="{project.id}"}}')
        dashboard_metrics = [
            "host.exporter.up",
            "host.cpu.percent",
            "host.memory.percent",
            "host.disk.usage_percent",
            "container.count",
            "container.cpu.percent",
            "container.memory.usage_percent",
            "container.disk.usage_bytes",
            "app.up",
            "app.http.rps",
            "app.http.error_rate",
            "app.http.p95_ms",
            "db.up",
            "db.connections.active",
            "db.connections.max",
            "db.connections.utilization_percent",
            "db.long_transactions",
            "db.lock_waits",
            "db.deadlocks_total",
            "db.cache_hit_percent",
            "db.replication_lag_seconds",
            "db.slow_queries",
        ]

        async def read_metric(key: str):
            expression = project_metric_promql(key, project.id, **metric_scope)
            if not expression:
                return key, None
            rows = await client.query(expression)
            if not rows:
                return key, None
            values = []
            for row in rows:
                try:
                    value = float(row.get("value", [0, None])[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if math.isfinite(value):
                    values.append(value)
            if not values:
                return key, None
            # Container expressions return one series per service/container.
            # Reduce them deliberately for the project overview instead of
            # accidentally displaying whichever series Prometheus returned first.
            if key in {"container.cpu.percent", "container.disk.usage_bytes"}:
                return key, sum(values)
            if key == "container.memory.usage_percent":
                return key, max(values)
            return key, values[0]

        metric_rows = await asyncio.gather(
            *(read_metric(key) for key in dashboard_metrics), return_exceptions=True
        )
        signals = {
            "prometheus.targets.up": float(sum(float(x.get("value", [0, 0])[1]) for x in targets))
        }
        for row in metric_rows:
            if not isinstance(row, BaseException) and row[1] is not None:
                signals[row[0]] = row[1]
        snapshot = {
            "project_id": str(project.id),
            "observed_at": __import__("datetime").datetime.now().astimezone(),
            "signals": signals,
            "resource_signals": {},
            "resources": {"prometheus": targets},
            "collector_status": {"prometheus": {"ok": True, "error": None}},
        }
    except Exception as exc:
        snapshot = {
            "project_id": str(project.id),
            "observed_at": __import__("datetime").datetime.now().astimezone(),
            "signals": {},
            "resource_signals": {},
            "resources": {"prometheus": {"error": str(exc)}},
            "collector_status": {"prometheus": {"ok": False, "error": str(exc)}},
        }
    try:
        current_alerts = await PrometheusClient().alerts()
        snapshot["resources"]["active_alerts"] = [
            {
                "alertname": (item.get("labels") or {}).get("alertname") or "PrometheusAlert",
                "severity": (item.get("labels") or {}).get("severity", "warning"),
                "labels": item.get("labels") or {},
                "annotations": item.get("annotations") or {},
                "value": item.get("value"),
            }
            for item in current_alerts
            if item.get("state") == "firing"
            and str((item.get("labels") or {}).get("project_id") or "") == str(project.id)
        ][:50]
        snapshot["resources"]["active_alerts_source"] = "prometheus"
    except Exception as exc:  # noqa: BLE001
        snapshot["resources"]["active_alerts"] = []
        snapshot["resources"]["active_alerts_source"] = "unavailable"
        snapshot["collector_status"]["prometheus"] = {
            "ok": False,
            "error": f"实时告警状态查询失败：{exc}",
        }
    return {
        "snapshot": snapshot,
        "collector_status": snapshot["collector_status"],
        "observed_at": snapshot["observed_at"],
    }

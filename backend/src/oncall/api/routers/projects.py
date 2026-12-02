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
from oncall.infrastructure.db.models import AlertmanagerAlert, MonitoredServer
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
        database = ProjectService.database_profile_from_url(dto.database_url)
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
        database_profiles=[database],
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
    has_http_metrics = any(int(x.get("routes", 0) or 0) > 0 for x in sources if x.get("ok"))
    has_process_metrics = any(bool(x.get("process_metrics")) for x in sources if x.get("ok"))
    warnings = []
    if checks[-1]["ok"] and not has_http_metrics:
        warnings.append(
            "指标地址可访问，但没有识别到带路由和状态码的 HTTP 指标；请求率、错误率和延迟规则暂时没有有效数据。"
        )
    if checks[-1]["ok"] and not has_process_metrics:
        warnings.append(
            "指标地址可访问，但没有识别到 Python process_* 指标；进程 CPU、内存、文件数和运行时长暂时没有有效数据。"
        )
    observability = snap.resources.get("observability") or {}
    log_result = observability.get("logs") or {}
    database_result = observability.get("database") or {}
    checks.extend(
        [
            {"key": "logs", "ok": bool(log_result.get("ok")), "error": log_result.get("error")},
            {
                "key": "database",
                "ok": bool(database_result.get("ok")),
                "error": database_result.get("error"),
            },
        ]
    )
    return {
        "ok": all(x["ok"] for x in checks),
        "checks": checks,
        "capabilities": {
            "host_metrics": checks[0]["ok"],
            "gpu_metrics": "host.gpu.available" in snap.signals,
            "http_metrics": has_http_metrics,
            "process_metrics": has_process_metrics,
            "docker_logs": bool(log_result.get("ok")),
            "database_health": bool(database_result.get("ok")),
            "slow_sql": bool((database_result.get("capabilities") or {}).get("slow_sql")),
        },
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
            "has_http_metrics": any(
                x.startswith(("http_", "starlette_", "django_", "flask_")) for x in names
            ),
        },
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
        targets = await client.query(f'up{{project_id="{project.id}"}}')
        dashboard_metrics = [
            "host.exporter.up",
            "host.cpu.percent",
            "host.memory.percent",
            "host.disk.usage_percent",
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
        ]

        async def read_metric(key: str):
            expression = project_metric_promql(key, project.id)
            if not expression:
                return key, None
            rows = await client.query(expression)
            if not rows:
                return key, None
            try:
                value = float(rows[0].get("value", [0, None])[1])
                return key, value if math.isfinite(value) else None
            except (TypeError, ValueError, IndexError):
                return key, None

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
    active = list(
        (
            await db.scalars(
                select(AlertmanagerAlert)
                .where(
                    AlertmanagerAlert.project_id == project.id, AlertmanagerAlert.status == "firing"
                )
                .order_by(AlertmanagerAlert.received_at.desc())
                .limit(50)
            )
        ).all()
    )
    snapshot["resources"]["active_alerts"] = [
        {
            "fingerprint": x.fingerprint,
            "alertname": x.alertname,
            "severity": x.severity,
            "labels": x.labels,
            "annotations": x.annotations,
            "value": x.value,
        }
        for x in active
    ]
    return {
        "snapshot": snapshot,
        "collector_status": snapshot["collector_status"],
        "observed_at": snapshot["observed_at"],
    }

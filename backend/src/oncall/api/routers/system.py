from __future__ import annotations

import logging
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.api.deps import current_user
from oncall.api.shared import _uuid, s
from oncall.application.project_service import ProjectService
from oncall.infrastructure.db.models import Project
from oncall.infrastructure.db.session import SessionFactory, get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/health")
async def health(request: Request):
    db_ok = False
    db_error = None
    try:
        async with SessionFactory() as db:
            await db.execute(text("select 1"))
            db_ok = True
    except Exception as exc:
        db_error = str(exc)
        logger.error("health check database probe failed: %s", exc)
    return {
        "ok": db_ok,
        "database": db_ok,
        "database_error": db_error,
        "checkpointer": bool(request.app.state.checkpointer),
        "checkpointer_error": getattr(request.app.state, "checkpointer_error", None),
        "feishu_ws_error": getattr(request.app.state, "feishu_ws_error", None),
        "feishu_ws_connected": bool(
            getattr(getattr(request.app.state, "feishu_ws_thread", None), "connected", False)
        ),
    }


@router.post("/api/webhooks/alertmanager")
async def alertmanager_webhook(
    payload: dict,
    request: Request,
    db: AsyncSession = Depends(get_session),
    x_alertmanager_token: str | None = Header(default=None),
):
    """Alertmanager is the only external alert decision point."""
    expected = s.alertmanager_webhook_token
    authorization = request.headers.get("authorization", "")
    bearer = authorization.removeprefix("Bearer ").strip()
    if expected and x_alertmanager_token != expected and bearer != expected:
        raise HTTPException(401, "invalid Alertmanager webhook token")
    from oncall.application.incident_service import IncidentService

    incidents = await IncidentService(db).on_alertmanager_webhook(payload)
    return {
        "ok": True,
        "received": len(payload.get("alerts") or []),
        "incidents": [str(x.id) for x in incidents],
    }


@router.get("/api/prometheus/projects/{pid}/database-metrics", response_class=PlainTextResponse)
async def prometheus_database_metrics(
    pid: str, token: str = Query(default=""), db: AsyncSession = Depends(get_session)
):
    """Expose Collector-derived PostgreSQL numbers for Prometheus scraping.

    The endpoint never returns SQL text, connection credentials or database
    structure. Detailed inspection remains an LLM-only diagnostic tool.
    """
    if s.prometheus_scrape_token and token != s.prometheus_scrape_token:
        raise HTTPException(401, "invalid Prometheus scrape token")
    project_id = _uuid(pid)
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    config = await ProjectService(db).runtime_config(project_id, include_disabled=False)
    from oncall.integrations.observability import RemoteObservabilityIntegration

    integration = RemoteObservabilityIntegration(
        config.server, config.log_sources, config.database_profiles
    )
    signals: dict[str, float] = {"db.up": 0.0}
    try:
        result = await integration.query_database(
            [
                "availability",
                "connections",
                "long_transactions",
                "lock_waits",
                "deadlocks",
                "replication",
                "cache_hit",
                "slow_queries",
            ]
        )
        payload = result.data if isinstance(result.data, dict) else {}
        signals.update({key: float(value) for key, value in (payload.get("signals") or {}).items()})
        if not result.ok:
            signals["db.up"] = 0.0
    except Exception:
        logger.exception("database metrics scrape failed for project %s", project_id)
        signals["db.up"] = 0.0
    names = {
        "db.up": "oncall_postgres_up",
        "db.connections.active": "oncall_postgres_connections_active",
        "db.connections.max": "oncall_postgres_connections_max",
        "db.connections.utilization_percent": "oncall_postgres_connections_utilization_percent",
        "db.long_transactions": "oncall_postgres_long_transactions",
        "db.lock_waits": "oncall_postgres_lock_waits",
        "db.deadlocks_total": "oncall_postgres_deadlocks_total",
        "db.cache_hit_percent": "oncall_postgres_cache_hit_percent",
        "db.replication_lag_seconds": "oncall_postgres_replication_lag_seconds",
        "db.slow_queries": "oncall_postgres_slow_queries",
    }
    lines = []
    for source_name, metric_name in names.items():
        if source_name not in signals:
            continue
        metric_type = "counter" if source_name == "db.deadlocks_total" else "gauge"
        lines.extend(
            [f"# TYPE {metric_name} {metric_type}", f"{metric_name} {signals[source_name]:.12g}"]
        )
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@router.get(
    "/api/prometheus/projects/{pid}/application-metrics/{source_id}",
    response_class=PlainTextResponse,
)
async def prometheus_application_metrics(
    pid: str,
    source_id: str,
    token: str = Query(default=""),
    db: AsyncSession = Depends(get_session),
):
    """Relay one configured application endpoint to Prometheus.

    This keeps target credentials inside Oncall and gives Prometheus a stable
    network path. The response is passed through unchanged and no rule is
    evaluated by the application.
    """
    if s.prometheus_scrape_token and token != s.prometheus_scrape_token:
        raise HTTPException(401, "invalid Prometheus scrape token")
    project_id = _uuid(pid)
    wanted_source_id = _uuid(source_id, "metrics source")
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    config = await ProjectService(db).runtime_config(project_id, include_disabled=False)
    source = next((item for item in config.metrics_sources if item.id == wanted_source_id), None)
    if source is None:
        raise HTTPException(404, "metrics source not found")
    import base64

    headers: dict[str, str] = {}
    if source.auth_type == "bearer" and source.token:
        headers["Authorization"] = f"Bearer {source.token}"
    elif source.auth_type == "basic" and source.token:
        headers["Authorization"] = "Basic " + base64.b64encode(source.token.encode()).decode()
    try:
        async with httpx.AsyncClient(
            timeout=source.scrape_timeout_ms / 1000, trust_env=False
        ) as client:
            response = await client.get(source.url, headers=headers)
            response.raise_for_status()
    except Exception as exc:
        raise HTTPException(502, f"application metrics unavailable: {exc}")
    return PlainTextResponse(response.text, media_type="text/plain; version=0.0.4")


@router.get(
    "/api/prometheus/projects/{pid}/server-metrics/{component}",
    response_class=PlainTextResponse,
)
async def prometheus_server_metrics(
    pid: str,
    component: Literal["node", "gpu", "container"],
    token: str = Query(default=""),
    db: AsyncSession = Depends(get_session),
):
    if not s.prometheus_proxy_server_scrapes:
        raise HTTPException(404, "server metrics proxy disabled")
    if s.prometheus_scrape_token and token != s.prometheus_scrape_token:
        raise HTTPException(401, "invalid Prometheus scrape token")
    project = await db.get(Project, _uuid(pid))
    if project is None or not project.enabled:
        raise HTTPException(404, "project not enabled")
    config = await ProjectService(db).runtime_config(project.id, include_disabled=False)
    server = config.server
    url = {
        "node": server.node_metrics_url,
        "gpu": server.gpu_metrics_url,
        "container": server.container_metrics_url,
    }[component] if server and server.enabled else None
    if not url:
        raise HTTPException(404, "server metrics source not enabled")
    try:
        async with httpx.AsyncClient(
            timeout=6, follow_redirects=True, trust_env=False
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "server metrics unavailable") from exc
    metrics_text = response.text
    if component == "container" and server and server.collector_url and server.collector_token:
        log_source = next((item for item in config.log_sources if item.enabled), None)
        parser_config = (log_source.parser_config or {}) if log_source else {}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0), trust_env=False) as client:
                disk_response = await client.post(
                    server.collector_url.rstrip("/") + "/v1/docker/disk-metrics",
                    headers={"X-Oncall-Token": server.collector_token},
                    json={
                        "compose_project": parser_config.get("compose_project"),
                        "services": parser_config.get("services", []),
                    },
                )
                disk_response.raise_for_status()
                metrics_text = metrics_text.rstrip() + "\n" + disk_response.text
        except httpx.HTTPError as exc:
            logger.warning("container writable-layer metrics unavailable for project %s: %s", project.id, exc)
    return PlainTextResponse(metrics_text, media_type="text/plain; version=0.0.4")


@router.get("/api/monitoring/metrics")
async def metrics(
    project_id: str,
    metric_key: str,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    pid = _uuid(project_id, "project_id")
    if not await ProjectService(db).get(pid, user.id):
        raise HTTPException(404, "project not found")
    from oncall.integrations.prometheus_api import PrometheusClient

    if not metric_key.replace("_", "").replace(":", "").isalnum():
        raise HTTPException(400, "invalid Prometheus metric name")
    try:
        rows = await PrometheusClient().query(f'{metric_key}{{project_id="{pid}"}}')
    except Exception as exc:
        raise HTTPException(502, f"Prometheus query failed: {exc}")
    return [
        {"metric": x.get("metric", {}), "value": x.get("value"), "values": x.get("values", [])}
        for x in rows
    ]

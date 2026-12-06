from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

import asyncpg
import docker
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from oncall.domain.query_window import parse_window
from oncall.security.redact import redact_text

app = FastAPI(title="PulseOps Collector", docs_url=None, redoc_url=None)

# Bound log work by bytes rather than by a small fixed tail count. This lets
# time-window searches cover older matches while keeping memory use bounded.
_LOG_SCAN_BYTE_BUDGET = 64 * 1024 * 1024
_DISK_METRICS_CACHE_TTL_SECONDS = 30.0
_disk_metrics_cache: dict[tuple[str, tuple[str, ...]], tuple[float, list[dict[str, object]]]] = {}
_disk_metrics_cache_lock = threading.Lock()


def _auth(
    authorization: str | None = Header(default=None),
    x_oncall_token: str | None = Header(default=None),
) -> None:
    expected = os.getenv("ONCALL_COLLECTOR_TOKEN", "oncall-development-token")
    supplied = x_oncall_token or ((authorization or "").removeprefix("Bearer ").strip())
    if not supplied or supplied != expected:
        raise HTTPException(401, "invalid collector token")


class DiscoverRequest(BaseModel):
    target_urls: list[str] = Field(default_factory=list, max_length=10)


class LogQuery(DiscoverRequest):
    compose_project: str | None = None
    services: list[str] = Field(default_factory=list, max_length=50)
    query: str = ""
    level: str | None = None
    start: str | None = None
    end: str | None = None
    request_id: str | None = None

    @model_validator(mode="after")
    def validate_window(self):
        if self.start is not None or self.end is not None:
            parse_window(self.start, self.end, days=1)
        return self

    since_minutes: int = Field(default=10, ge=1, le=1440)
    limit: int = Field(default=200, ge=1, le=1000)


class SlowLogQuery(LogQuery):
    start: str
    end: str
    min_duration_ms: int = Field(default=0, ge=0, le=86400000)


def _slow_event(message: str, fields: dict, minimum: int) -> dict | None:
    if fields.get("event") == "slow_sql":
        duration = fields.get("duration_ms")
        statement = fields.get("query") or fields.get("statement")
    else:
        match = re.search(
            r"\bduration:\s*([0-9]+(?:\.[0-9]+)?)\s*ms\s+(?:statement:\s*|execute\s+[^:]+:\s*)(.*)",
            message,
            re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return None
        duration = match[1]
        statement = match[2]
    if not isinstance(duration, int | float | str) or isinstance(duration, bool):
        return None
    try:
        ms = float(duration)
    except (TypeError, ValueError, OverflowError):
        return None
    if isinstance(duration, bool) or not math.isfinite(ms) or ms < minimum:
        return None
    event: dict[str, float | bool | str] = {"duration_ms": ms}
    if isinstance(statement, str) and statement.strip():
        safe_statement = redact_text(statement.strip())
        safe_statement = re.sub(r"'(?:''|[^'])*'", "'?'", safe_statement)
        safe_statement = re.sub(r"\b\d+(?:\.\d+)?\b", "?", safe_statement)
        event["query"] = safe_statement[:2000]
    if fields.get("event") == "slow_sql" and fields.get("synchronous") is True:
        event["synchronous"] = True
    for key in ("request_id", "trace_id", "query_id"):
        value = fields.get(key)
        if isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,128}", value):
            event[key] = value
    return event


def _slow_sql_logging_enabled(setting: str) -> bool:
    return setting.strip().lower() not in {"-1", "-1ms", "off"}


def _slow_query_threshold_ms(setting: str, fallback_ms: float = 500.0) -> float:
    """Use PostgreSQL's slow-log threshold for pg_stat_statements matching.

    When statement logging is disabled, retain a useful 500 ms diagnostic
    threshold so the statistics view still distinguishes slow query patterns.
    """
    match = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(us|ms|s|min|h|d)?", setting.strip().lower())
    if not match:
        return fallback_ms
    value = float(match.group(1))
    if value < 0:
        return fallback_ms
    factor = {
        "us": 0.001,
        "ms": 1.0,
        "s": 1000.0,
        "min": 60_000.0,
        "h": 3_600_000.0,
        "d": 86_400_000.0,
    }.get(match.group(2) or "ms", 1.0)
    return value * factor


class DatabaseRequest(BaseModel):
    dsn: str
    checks: list[
        Literal[
            "availability",
            "connections",
            "long_transactions",
            "lock_waits",
            "blocking_chain",
            "deadlocks",
            "replication",
            "slow_queries",
            "cache_hit",
        ]
    ] = Field(default_factory=list, max_length=9)
    slow_query_limit: int = Field(default=10, ge=1, le=50)


class RuntimeQuery(DiscoverRequest):
    compose_project: str | None = None
    services: list[str] = Field(default_factory=list, max_length=20)
    checks: list[Literal["status", "cpu", "memory", "restarts", "oom", "processes", "ports"]] = (
        Field(default_factory=list, max_length=7)
    )
    top_n: int = Field(default=5, ge=1, le=20)


class ContainerDiskMetricsRequest(DiscoverRequest):
    compose_project: str | None = None
    services: list[str] = Field(default_factory=list, max_length=50)


def _docker_client():
    return docker.from_env(timeout=6)


def _container_row(c) -> dict:
    attrs = c.attrs
    labels = attrs.get("Config", {}).get("Labels") or {}
    health_status = (attrs.get("State", {}).get("Health") or {}).get("Status")
    return {
        "id": c.id[:12],
        "name": c.name,
        "image": (attrs.get("Config", {}).get("Image") or "")[:300],
        "status": c.status,
        "health_status": health_status,
        "compose_project": labels.get("com.docker.compose.project"),
        "compose_service": labels.get("com.docker.compose.service"),
        "ports": attrs.get("NetworkSettings", {}).get("Ports") or {},
    }


def _target_ports(urls: list[str]) -> set[int]:
    ports: set[int] = set()
    for value in urls:
        try:
            p = urlsplit(value)
            ports.add(p.port or (443 if p.scheme == "https" else 80))
        except ValueError:
            continue
    return ports


def _discover_sync(urls: list[str]) -> dict:
    client = _docker_client()
    try:
        rows = [_container_row(c) for c in client.containers.list()]
    finally:
        client.close()
    wanted = _target_ports(urls)
    primary: list[dict] = []
    for row in rows:
        for binding in row["ports"].values():
            if any(int(x.get("HostPort", 0)) in wanted for x in (binding or [])):
                primary.append(row)
                break
    projects = {x["compose_project"] for x in primary if x.get("compose_project")}
    excluded = re.compile(
        r"(^|[/_-])(postgres|mysql|mariadb|redis|mongo|etcd|minio|milvus)([:/_-]|$)", re.I
    )
    matched = [
        row
        for row in rows
        if row in primary
        or (row.get("compose_project") in projects and not excluded.search(row.get("image", "")))
    ]
    return {
        "ok": bool(matched),
        "compose_project": next(iter(projects), None),
        "containers": matched,
        "discovered_count": len(rows),
        "error": None if matched else "没有根据 Metrics 端口匹配到业务容器",
    }


@app.get("/health", dependencies=[Depends(_auth)])
async def health():
    try:
        result = await asyncio.to_thread(_discover_sync, [])
        return {"ok": True, "docker": True, "containers": result["discovered_count"]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "docker": False, "error": redact_text(str(exc))}


@app.post("/v1/docker/discover", dependencies=[Depends(_auth)])
async def discover(req: DiscoverRequest):
    try:
        return await asyncio.to_thread(_discover_sync, req.target_urls)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "containers": [], "error": redact_text(str(exc))}


def _logs_sync(req: LogQuery) -> dict:
    # A manual Compose scope is authoritative. It avoids relying on the
    # externally visible URL port, which is often Nginx rather than the
    # container's published port.
    discovery = None if req.compose_project else _discover_sync(req.target_urls)
    client = _docker_client()
    try:
        selected = []
        for c in client.containers.list():
            row = _container_row(c)
            if req.compose_project and row.get("compose_project") != req.compose_project:
                continue
            if req.services and row.get("compose_service") not in req.services:
                continue
            if not req.compose_project:
                ids = {x["id"] for x in (discovery or {}).get("containers", [])}
                if row["id"] not in ids:
                    continue
            selected.append(c)
        lines: deque[dict] = deque(maxlen=req.limit)
        matched_count = 0
        error_count = 0
        exception_count = 0
        since = int(time.time()) - req.since_minutes * 60
        bounds = parse_window(req.start, req.end, days=1) if req.start else None
        time_args = {"since": since}
        if bounds:
            time_args = {
                "since": math.floor(bounds[0].timestamp()),
                "until": math.ceil(bounds[1].timestamp()),
            }
        capped = False
        bytes_scanned = 0
        needle = req.query.lower().strip()
        level = (req.level or "").upper().strip()

        def process_entry(c, raw_line: str) -> None:
            nonlocal matched_count, error_count, exception_count, capped
            stamp, _, message = raw_line.partition(" ")
            if bounds:
                try:
                    observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if not bounds[0] <= observed < bounds[1]:
                        return
                except (TypeError, ValueError):
                    capped = True
                    return
            fields = {}
            if message.startswith("{") and (req.request_id or isinstance(req, SlowLogQuery)):
                try:
                    decoded = json.loads(message)
                    if isinstance(decoded, dict):
                        fields = decoded
                except ValueError:
                    pass
            if req.request_id and fields.get("request_id") != req.request_id:
                return
            if isinstance(req, SlowLogQuery):
                event = _slow_event(message, fields, req.min_duration_ms)
                if event is not None:
                    matched_count += 1
                    lines.append({"container": c.name, "timestamp": stamp, **event})
                return
            clean = redact_text(raw_line)[:4000]
            if needle and needle not in clean.lower():
                return
            if level and level not in clean.upper():
                return
            matched_count += 1
            error_count += int(bool(re.search(r"\b(ERROR|FATAL|PANIC)\b", clean, re.I)))
            exception_count += int(
                "Traceback (most recent call last)" in clean
                or bool(re.search(r"\w+(Error|Exception):", clean))
            )
            lines.append({"container": c.name, "line": clean})

        for c in selected:
            stream = c.logs(
                stdout=True,
                stderr=True,
                timestamps=True,
                tail="all",
                stream=True,
                follow=False,
                **time_args,
            )
            pending = b""
            try:
                for chunk in stream:
                    remaining = _LOG_SCAN_BYTE_BUDGET - bytes_scanned
                    if remaining <= 0:
                        capped = True
                        break
                    if len(chunk) > remaining:
                        chunk = chunk[:remaining]
                        capped = True
                    bytes_scanned += len(chunk)
                    parts = (pending + chunk).splitlines(keepends=True)
                    pending = b""
                    for part in parts:
                        if part.endswith((b"\n", b"\r")):
                            process_entry(c, part.decode("utf-8", errors="replace").rstrip("\r\n"))
                        else:
                            pending = part
                    if capped:
                        break
                if pending and not capped:
                    process_entry(c, pending.decode("utf-8", errors="replace"))
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            if capped:
                break
        capped |= matched_count > req.limit
        return {
            "ok": bool(selected),
            "containers": [c.name for c in selected],
            "lines": lines,
            "matched_count": matched_count,
            "truncated": capped,
            "request_id_filter": req.request_id,
            "window": {"start": req.start, "end": req.end} if bounds else None,
            "error_count": error_count,
            "exception_count": exception_count,
            "error": None
            if selected
            else ((discovery or {}).get("error") or "没有匹配到手动指定的 Docker Compose 容器"),
        }
    finally:
        client.close()


def _runtime_sync(req: RuntimeQuery) -> dict:
    discovery = None if req.compose_project else _discover_sync(req.target_urls)
    discovered_ids = {x["id"] for x in (discovery or {}).get("containers", [])}
    checks = set(req.checks or ["status", "cpu", "memory", "restarts", "oom", "processes", "ports"])
    client = _docker_client()
    try:
        selected = []
        for container in client.containers.list(all=True):
            row = _container_row(container)
            if req.compose_project and row.get("compose_project") != req.compose_project:
                continue
            if req.services and row.get("compose_service") not in req.services:
                continue
            if not req.compose_project and row["id"] not in discovered_ids:
                continue
            selected.append(container)
        rows = []
        for container in selected:
            container.reload()
            attrs = container.attrs
            state = attrs.get("State", {})
            base = _container_row(container)
            row = {"id": base["id"], "name": base["name"], "service": base.get("compose_service")}
            if "status" in checks:
                row["status"] = base["status"]
                row["health_status"] = base.get("health_status")
            if "restarts" in checks:
                row["restart_count"] = int(attrs.get("RestartCount", 0) or 0)
            if "oom" in checks:
                row["oom_killed"] = bool(state.get("OOMKilled", False))
            if "ports" in checks:
                row["ports"] = base["ports"]
            if checks & {"cpu", "memory"} and base["status"] == "running":
                try:
                    stats = container.stats(stream=False)
                except Exception as exc:
                    stats = {}
                    row["stats_error"] = redact_text(str(exc))
                cpu_delta = float(
                    stats.get("cpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0)
                ) - float(stats.get("precpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0))
                system_delta = float(stats.get("cpu_stats", {}).get("system_cpu_usage", 0)) - float(
                    stats.get("precpu_stats", {}).get("system_cpu_usage", 0)
                )
                online = float(stats.get("cpu_stats", {}).get("online_cpus", 1) or 1)
                if "cpu" in checks and stats:
                    row["cpu_percent"] = (
                        (cpu_delta / system_delta * online * 100.0)
                        if system_delta > 0 and cpu_delta >= 0
                        else 0.0
                    )
                memory = stats.get("memory_stats", {})
                usage = float(memory.get("usage", 0) or 0) - float(
                    memory.get("stats", {}).get("cache", 0) or 0
                )
                configured_limit = float((attrs.get("HostConfig") or {}).get("Memory", 0) or 0)
                if "memory" in checks and stats:
                    row.update(
                        {
                            "memory_bytes": max(0.0, usage),
                            # Docker stats may report the host/VM memory ceiling
                            # when no cgroup limit is configured. Only use the
                            # explicit container limit for a percentage.
                            "memory_limit_bytes": configured_limit or None,
                            "memory_limit_configured": configured_limit > 0,
                            "memory_percent": (
                                max(0.0, usage) / configured_limit * 100.0
                                if configured_limit > 0
                                else None
                            ),
                        }
                    )
            if "processes" in checks and base["status"] == "running":
                try:
                    top = container.top(ps_args="-eo pid,ppid,user,%cpu,%mem,comm,args")
                    titles = top.get("Titles", [])
                    row["processes"] = [
                        dict(zip(titles, item, strict=False))
                        for item in top.get("Processes", [])[: req.top_n]
                    ]
                except Exception as exc:  # process visibility differs by Docker platform
                    row["processes_error"] = redact_text(str(exc))
            rows.append(row)
        rows.sort(
            key=lambda x: (
                float(x.get("cpu_percent") or 0),
                float(x.get("memory_percent") or 0),
            ),
            reverse=True,
        )
        return {
            "ok": bool(selected),
            "containers": rows,
            "checks": sorted(checks),
            "error": None
            if selected
            else ((discovery or {}).get("error") or "没有匹配到手动指定的 Docker Compose 容器"),
        }
    finally:
        client.close()


def _prometheus_label(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _container_disk_metrics_sync(req: ContainerDiskMetricsRequest) -> str:
    project = (req.compose_project or "").strip()
    services = tuple(sorted({x.strip() for x in req.services if x.strip()}))
    if not project:
        return "# No Compose project configured for container writable-layer metrics.\n"
    key = (project, services)
    now = time.monotonic()
    with _disk_metrics_cache_lock:
        cached = _disk_metrics_cache.get(key)
        if cached and now - cached[0] < _DISK_METRICS_CACHE_TTL_SECONDS:
            rows = cached[1]
        else:
            rows = []
            client = _docker_client()
            try:
                containers = client.containers.list()
                for container in containers:
                    attrs = container.attrs
                    labels = attrs.get("Config", {}).get("Labels") or {}
                    if labels.get("com.docker.compose.project") != project:
                        continue
                    service = labels.get("com.docker.compose.service") or ""
                    if services and service not in services:
                        continue
                    try:
                        detail_url = client.api._url("/containers/{0}/json", container.id)
                        response = client.api._get(detail_url, params={"size": 1})
                        sized = client.api._result(response, True)
                        size_bytes = sized.get("SizeRw")
                    except Exception:
                        continue
                    if not isinstance(size_bytes, int) or size_bytes < 0:
                        continue
                    rows.append(
                        {
                            "name": container.name,
                            "service": service,
                            "project": project,
                            "bytes": size_bytes,
                        }
                    )
            finally:
                client.close()
            _disk_metrics_cache[key] = (now, rows)

    lines = [
        "# HELP oncall_container_writable_layer_bytes Container writable-layer size from Docker Engine.",
        "# TYPE oncall_container_writable_layer_bytes gauge",
    ]
    for row in rows:
        labels = ",".join(
            f'{name}="{_prometheus_label(value)}"'
            for name, value in (
                ("name", row["name"]),
                ("container_label_com_docker_compose_project", row["project"]),
                ("container_label_com_docker_compose_service", row["service"]),
            )
        )
        lines.append(f"oncall_container_writable_layer_bytes{{{labels}}} {row['bytes']}")
    return "\n".join(lines) + "\n"


@app.post("/v1/runtime/diagnose", dependencies=[Depends(_auth)])
async def runtime(req: RuntimeQuery):
    try:
        return await asyncio.to_thread(_runtime_sync, req)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "containers": [], "error": redact_text(str(exc))}


@app.post("/v1/docker/disk-metrics", dependencies=[Depends(_auth)])
async def docker_disk_metrics(req: ContainerDiskMetricsRequest):
    try:
        text = await asyncio.to_thread(_container_disk_metrics_sync, req)
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, redact_text(str(exc))) from exc


@app.post("/v1/logs/search", dependencies=[Depends(_auth)])
async def logs(req: LogQuery):
    try:
        return await asyncio.to_thread(_logs_sync, req)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "lines": [], "error": redact_text(str(exc))}


@app.post("/v1/logs/slow-sql", dependencies=[Depends(_auth)])
async def slow_sql_logs(req: SlowLogQuery):
    return await asyncio.to_thread(_logs_sync, req)


async def _database(
    dsn: str, checks: Sequence[str] | None = None, slow_query_limit: int = 10
) -> dict:
    conn = await asyncpg.connect(dsn=dsn, timeout=6, statement_cache_size=0)
    try:
        requested = set(
            checks
            or [
                "availability",
                "connections",
                "long_transactions",
                "lock_waits",
                "blocking_chain",
                "deadlocks",
                "replication",
                "slow_queries",
                "cache_hit",
            ]
        )
        signals = {"db.up": 1.0} if "availability" in requested else {}
        if "connections" in requested:
            max_connections = int(await conn.fetchval("SHOW max_connections"))
            active = int(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
                )
            )
            signals.update(
                {
                    "db.connections.active": float(active),
                    "db.connections.max": float(max_connections),
                    "db.connections.utilization_percent": active / max_connections * 100.0
                    if max_connections
                    else 0.0,
                }
            )
        if "long_transactions" in requested:
            signals["db.long_transactions"] = float(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE xact_start IS NOT NULL AND now()-xact_start > interval '5 minutes' AND pid <> pg_backend_pid()"
                )
            )
        if "lock_waits" in requested:
            signals["db.lock_waits"] = float(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock'"
                )
            )
        if requested & {"deadlocks", "cache_hit"}:
            stats = await conn.fetchrow(
                "SELECT COALESCE(sum(deadlocks),0) deadlocks, CASE WHEN sum(blks_hit)+sum(blks_read)=0 THEN 100 ELSE 100.0*sum(blks_hit)/(sum(blks_hit)+sum(blks_read)) END cache_hit FROM pg_stat_database"
            )
            if "deadlocks" in requested:
                signals["db.deadlocks_total"] = float(stats["deadlocks"])
            if "cache_hit" in requested:
                signals["db.cache_hit_percent"] = float(stats["cache_hit"] or 0)
        has_replication = False
        if "replication" in requested:
            in_recovery = bool(await conn.fetchval("SELECT pg_is_in_recovery()"))
            if in_recovery:
                lag = await conn.fetchval(
                    "SELECT EXTRACT(EPOCH FROM now()-pg_last_xact_replay_timestamp())"
                )
                has_replication = True
            else:
                replication_state = await conn.fetchrow(
                    "SELECT count(*) AS replicas, max(EXTRACT(EPOCH FROM replay_lag)) AS lag_seconds FROM pg_stat_replication"
                )
                has_replication = int(replication_state["replicas"] or 0) > 0
                lag = replication_state["lag_seconds"] if has_replication else None
            # No replica means this signal is not applicable. Do not publish a
            # fabricated zero that looks like a measured healthy replication lag.
            if lag is not None:
                signals["db.replication_lag_seconds"] = max(0.0, float(lag))
        blocking = []
        if "blocking_chain" in requested:
            blocking_rows = await conn.fetch(
                "SELECT blocked.pid blocked_pid, blocking.pid blocking_pid, left(blocked.query,300) blocked_query, left(blocking.query,300) blocking_query FROM pg_stat_activity blocked JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) blocker(pid) ON true JOIN pg_stat_activity blocking ON blocking.pid=blocker.pid LIMIT 20"
            )
            blocking = [
                {
                    "blocked_pid": int(r["blocked_pid"]),
                    "blocking_pid": int(r["blocking_pid"]),
                    "blocked_query": redact_text(r["blocked_query"] or ""),
                    "blocking_query": redact_text(r["blocking_query"] or ""),
                }
                for r in blocking_rows
            ]
        slow: list[dict] = []
        has_statements = None
        slow_sql_logging = None
        slow_sql_log_min_duration = None
        slow_query_threshold_ms = None
        if "slow_queries" in requested:
            slow_sql_log_min_duration = str(
                await conn.fetchval("SHOW log_min_duration_statement")
            )
            slow_sql_logging = _slow_sql_logging_enabled(slow_sql_log_min_duration)
            slow_query_threshold_ms = _slow_query_threshold_ms(slow_sql_log_min_duration)
            has_statements = bool(
                await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements')"
                )
            )
            if has_statements:
                rows = await conn.fetch(
                    "SELECT calls, round(mean_exec_time::numeric,2) mean_ms, round(total_exec_time::numeric,2) total_ms, round(max_exec_time::numeric,2) max_ms, left(query,300) query FROM pg_stat_statements WHERE query NOT ILIKE '%pg_stat_statements%' AND max_exec_time >= $1 ORDER BY max_exec_time DESC LIMIT $2",
                    slow_query_threshold_ms,
                    slow_query_limit,
                )
                slow = [
                    {
                        "calls": int(r["calls"]),
                        "mean_ms": float(r["mean_ms"]),
                        "total_ms": float(r["total_ms"]),
                        "max_ms": float(r["max_ms"]),
                        "query": redact_text(r["query"]),
                    }
                    for r in rows
                ]
            if has_statements:
                signals["db.slow_queries"] = float(len(slow))
        result = {
            "ok": True,
            "signals": signals,
            "capabilities": {
                "checked": sorted(requested),
                "activity": bool(requested & {"connections", "long_transactions"}),
                "locks": bool(requested & {"lock_waits", "blocking_chain"}),
                "slow_sql": has_statements,
                "slow_sql_logging": slow_sql_logging,
                "slow_sql_log_min_duration": slow_sql_log_min_duration,
                "slow_query_threshold_ms": slow_query_threshold_ms,
                "replication": has_replication if "replication" in requested else None,
            },
        }
        if "slow_queries" in requested:
            result["slow_queries"] = slow
        if "blocking_chain" in requested:
            result["blocking_chain"] = blocking
        return result
    finally:
        await conn.close()


@app.post("/v1/database/diagnose", dependencies=[Depends(_auth)])
async def database(req: DatabaseRequest):
    try:
        return await _database(req.dsn, req.checks, req.slow_query_limit)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "signals": {"db.up": 0.0}, "error": redact_text(str(exc))}


def run() -> None:
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("ONCALL_COLLECTOR_HOST", "0.0.0.0"),
        port=int(os.getenv("ONCALL_COLLECTOR_PORT", "9910")),
    )


if __name__ == "__main__":
    run()

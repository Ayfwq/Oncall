from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from oncall.domain.query_window import parse_window


def _duration(value) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        duration = float(value)
    except OverflowError:
        return None
    if math.isfinite(duration) and duration > 0:
        return duration
    return None


def request_record(row: dict) -> tuple[str, dict] | None:
    stamp, _, content = str(row.get("line", "")).partition(" ")
    try:
        record = json.loads(content)
    except ValueError:
        return None
    if isinstance(record, dict) and record.get("event") == "request":
        return stamp, record
    return None


def metric_sample_in_window(point, start: datetime, end: datetime) -> bool:
    if not isinstance(point, list | tuple) or len(point) != 2:
        return False
    try:
        timestamp, value = (float(item) for item in point)
    except (TypeError, ValueError, OverflowError):
        return False
    return start.timestamp() <= timestamp < end.timestamp() and math.isfinite(value)


def correlated_sql_sample(observations: list[dict], route: str, window: dict) -> dict | None:
    """Confirm one request's synchronous SQL time using raw, scoped observations."""
    if not route.startswith("/"):
        return None
    try:
        start, end = parse_window(window.get("start"), window.get("end"), days=7)
    except ValueError:
        return None

    def in_window(stamp) -> bool:
        try:
            return start <= datetime.fromisoformat(stamp) < end
        except (TypeError, ValueError):
            return False

    requests: dict[str, tuple[float, str]] = {}
    sql: list[tuple[str, float, str]] = []
    has_route_metrics = False
    for item in observations:
        ref = item.get("evidence_id")
        data = item.get("data")
        if item.get("ok") is not True or not ref or not isinstance(data, dict):
            continue
        source = item.get("source_tool")
        if source == "query_metric_history" and data.get("route") == route:
            has_route_metrics |= any(
                series.get("metric") in ("app.http.p95_ms", "app.http.p99_ms")
                and any(
                    metric_sample_in_window(sample, start, end)
                    for row in series.get("result", [])
                    for sample in (row.get("values") or row.get("sample_bounds", []))
                )
                for series in data.get("series", [])
            )
        elif source == "search_logs":
            for row in data.get("lines", []):
                parsed = request_record(row)
                if parsed is None:
                    continue
                stamp, record = parsed
                if not in_window(stamp) or record.get("route") != route:
                    continue
                request_id = record.get("request_id")
                total = _duration(record.get("elapsed_ms"))
                if isinstance(request_id, str) and request_id and total:
                    requests[request_id] = (total, ref)
        elif source == "search_slow_sql_logs":
            for record in data.get("records", []):
                request_id = record.get("request_id")
                duration = _duration(record.get("duration_ms"))
                if (
                    isinstance(request_id, str)
                    and request_id
                    and duration
                    and record.get("synchronous") is True
                    and in_window(record.get("timestamp"))
                ):
                    sql.append((request_id, duration, ref))
    if has_route_metrics:
        for request_id, duration, sql_ref in sql:
            request = requests.get(request_id)
            if request and duration <= request[0]:
                return {
                    "request_id": request_id,
                    "request_ms": request[0],
                    "sql_ms": duration,
                    "evidence_ids": [request[1], sql_ref],
                }
    return None


def next_latency_check(state: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if state.get("mode") != "investigate" or state.get("tool_calls_left", 0) <= 0:
        return None
    incident = state.get("incident_context") or {}
    alert = str(incident.get("anomaly_type") or "").casefold()
    if not any(marker in alert for marker in ("latency", "p95", "p99")):
        return None
    route = str(incident.get("resource_key") or "")
    window = state.get("fault_window") or {}
    if not route.startswith("/") or not window.get("start") or not window.get("end"):
        return None
    try:
        left, right = parse_window(window["start"], window["end"], days=1)
    except ValueError:
        return None
    allowed = set(state.get("allowed_tools") or [])
    called = {key.split(":", 1)[0] for key in state.get("called_tools") or []}
    remaining = allowed - called
    args = {key: window[key] for key in ("start", "end")}
    if "query_metric_history" in remaining:
        return "query_metric_history", {**args, "route": route, "metrics": ["app.http.p95_ms"]}
    if "search_logs" in remaining:
        return "search_logs", {**args, "query": route}
    if "search_slow_sql_logs" in remaining:
        for observation in reversed(state.get("evidence") or []):
            if observation.get("source_tool") != "search_logs" or observation.get("ok") is not True:
                continue
            for row in reversed((observation.get("data") or {}).get("lines", [])):
                parsed = request_record(row)
                if not parsed:
                    continue
                stamp, record = parsed
                try:
                    if not left <= datetime.fromisoformat(stamp) < right:
                        continue
                except (ValueError, TypeError):
                    continue
                req = record.get("request_id")
                if record.get("route") == route and isinstance(req, str) and 0 < len(req) <= 128:
                    return "search_slow_sql_logs", {**args, "request_id": req}
    return None

from __future__ import annotations

import httpx
from fastapi import HTTPException

from oncall.application.dtos import MonitoredServerDTO, ProjectRuntimeConfig
from oncall.bootstrap.config import get_settings

s = get_settings()


def _uuid(value: object, what: str = "id"):
    """Parse a path/query UUID; malformed ids are 404, matching the routes' semantics."""
    from uuid import UUID

    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(404, f"{what} not found")


async def _collector_check(server: MonitoredServerDTO) -> dict[str, object]:
    if not server.collector_url:
        return {"ok": False, "error": "未配置 PulseOps Collector 地址"}
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.get(
                server.collector_url.rstrip("/") + "/health",
                headers={"X-Oncall-Token": server.collector_token or ""},
            )
            response.raise_for_status()
            return response.json()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _project_runtime_payload(cfg: ProjectRuntimeConfig) -> dict[str, object]:
    data = cfg.model_dump(mode="json")
    for source in data.get("metrics_sources", []):
        source["token"] = None
    if data.get("server"):
        data["server"]["collector_token"] = None
    for profile in data.get("database_profiles", []):
        profile["password"] = None
    return data

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from oncall.api.deps import current_user
from oncall.api.shared import _collector_check, _uuid
from oncall.application.dtos import MonitoredServerCreateDTO, MonitoredServerDTO
from oncall.application.server_service import MonitoredServerService, to_dto
from oncall.infrastructure.db.session import get_session

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/servers")
async def list_servers(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    rows = await MonitoredServerService(db).list(user.id)
    return [
        {**to_dto(server).model_dump(mode="json"), "project_count": project_count}
        for server, project_count in rows
    ]


@router.post("/api/servers/test")
async def test_server_draft(dto: MonitoredServerCreateDTO, user=Depends(current_user)):
    from uuid import uuid4

    from oncall.integrations.server_exporters import ServerExportersIntegration

    server_dto = MonitoredServerDTO(id=uuid4(), **dto.model_dump())
    result = await ServerExportersIntegration(server_dto).collect()
    collector = (
        await _collector_check(server_dto)
        if server_dto.collector_url
        else {"ok": True, "configured": False}
    )
    return {
        "ok": result.ok and bool(collector.get("ok")),
        "signals": result.signals,
        "resource_signals": result.resource_signals,
        "resources": {**result.resources, "collector": collector},
        "error": result.error or collector.get("error"),
    }


@router.post("/api/servers")
async def create_server(
    dto: MonitoredServerCreateDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    try:
        row = await MonitoredServerService(db).create(user.id, dto)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return to_dto(row).model_dump(mode="json")


@router.put("/api/servers/{sid}")
async def update_server(
    sid: str,
    dto: MonitoredServerCreateDTO,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    row = await MonitoredServerService(db).update(_uuid(sid), user.id, dto)
    if row is None:
        raise HTTPException(404, "not found")
    return to_dto(row).model_dump(mode="json")


@router.post("/api/servers/{sid}/test")
async def test_server(
    sid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    from oncall.integrations.server_exporters import ServerExportersIntegration

    row = await MonitoredServerService(db).get(_uuid(sid), user.id)
    if row is None:
        raise HTTPException(404, "not found")
    server_dto = to_dto(row)
    server_dto.collector_token = MonitoredServerService(db).collector_token(row)
    result = await ServerExportersIntegration(server_dto).collect()
    collector = (
        await _collector_check(server_dto)
        if server_dto.collector_url
        else {"ok": True, "configured": False}
    )
    return {
        "ok": result.ok and bool(collector.get("ok")),
        "signals": result.signals,
        "resource_signals": result.resource_signals,
        "resources": {**result.resources, "collector": collector},
        "error": result.error or collector.get("error"),
    }


@router.delete("/api/servers/{sid}")
async def delete_server(
    sid: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    try:
        deleted = await MonitoredServerService(db).delete(_uuid(sid), user.id)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    if not deleted:
        raise HTTPException(404, "not found")
    return {"ok": True}

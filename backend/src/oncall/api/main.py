from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from starlette.routing import Route

from oncall.api.routers.conversations import chat, read_conversation_run
from oncall.api.routers.conversations import router as conversations_router
from oncall.api.routers.incidents import list_incident_procedures, review_incident_procedure
from oncall.api.routers.incidents import router as incidents_router
from oncall.api.routers.knowledge import router as knowledge_router
from oncall.api.routers.projects import router as projects_router
from oncall.api.routers.servers import router as servers_router
from oncall.api.routers.settings import router as settings_router
from oncall.api.routers.system import router as system_router
from oncall.api.shared import s
from oncall.application.ops_conversation import OpsConversationService
from oncall.application.workspace_service import ensure_local_user
from oncall.bootstrap.logging import configure_logging, set_request_id
from oncall.infrastructure.db.models import User
from oncall.infrastructure.db.session import SessionFactory
from oncall.tools.http import mcp_http

logger = logging.getLogger(__name__)
configure_logging(s.log_level, s.log_dir, s.log_retention_days, "api")


@asynccontextmanager
async def api_lifespan(app: FastAPI):
    import os

    if s.langgraph_strict_msgpack:
        os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")
    app.state.checkpointer = None
    logger.info("starting oncall api (env=%s)", s.env)
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        cm = AsyncPostgresSaver.from_conn_string(s.langgraph_database_url)
        cp = await cm.__aenter__()
        await cp.setup()
        app.state.checkpointer = cp
        app.state.checkpointer_cm = cm
        logger.info("langgraph checkpointer ready")
    except Exception as e:
        app.state.checkpointer_error = str(e)
        logger.error("langgraph checkpointer unavailable: %s", e)
    async with SessionFactory() as db:
        await ensure_local_user(db)
        for user_id in (await db.scalars(select(User.id))).all():
            await OpsConversationService(db).backfill_notifications(user_id)
        await db.commit()
        try:
            from oncall.integrations.prometheus_api import PrometheusProvisioner

            await PrometheusProvisioner(db).reconcile()
        except Exception:
            logger.exception("initial Prometheus configuration render failed")
    logger.info("local workspace ready")
    app.state.feishu_ws_thread = None
    if s.feishu_enabled:
        try:
            import asyncio

            from oncall.channels.feishu import start_ws_listener
            from oncall.channels.feishu_gateway import FeishuGateway, build_lark_callback

            loop = asyncio.get_running_loop()
            gateway = FeishuGateway(app.state.checkpointer)
            app.state.feishu_ws_thread = start_ws_listener(build_lark_callback(loop, gateway))
            logger.info("feishu websocket listener started")
        except Exception as e:
            app.state.feishu_ws_error = str(e)
            logger.error("feishu websocket listener failed: %s", e)
    yield
    logger.info("stopping oncall api")
    listener = getattr(app.state, "feishu_ws_thread", None)
    if listener:
        await asyncio.to_thread(listener.stop)
    if getattr(app.state, "checkpointer_cm", None):
        await app.state.checkpointer_cm.__aexit__(None, None, None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp_http.lifespan(), api_lifespan(app):
        yield


app = FastAPI(title="PulseOps · 巡脉智能运维平台", version="1.0.0", lifespan=lifespan)


app.router.routes.append(Route("/api/mcp", mcp_http, methods=["GET", "POST", "DELETE"]))


app.add_middleware(
    CORSMiddleware,
    allow_origins=[s.web_origin],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    from time import perf_counter
    from uuid import uuid4

    request_id = request.headers.get("x-request-id") or str(uuid4())
    request.state.request_id = request_id
    set_request_id(request_id)
    start = perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("request failed %s %s", request.method, request.url.path)
        raise
    duration_ms = (perf_counter() - start) * 1000
    logger.info(
        "%s %s -> %d (%.1f ms)", request.method, request.url.path, response.status_code, duration_ms
    )
    response.headers["x-request-id"] = request_id
    return response


app.include_router(system_router)
app.include_router(servers_router)
app.include_router(conversations_router)
app.include_router(projects_router)
app.include_router(incidents_router)
app.include_router(knowledge_router)
app.include_router(settings_router)


__all__ = [
    "app",
    "chat",
    "list_incident_procedures",
    "read_conversation_run",
    "review_incident_procedure",
    "run",
]


def run():
    uvicorn.run("oncall.api.main:app", host=s.host, port=s.port, reload=False)

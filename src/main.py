"""
FastAPI 应用入口 — 企业级多智能体协同问答系统
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import redis.asyncio as aioredis
import structlog
import uvicorn
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.config import settings
from src.control_plane.auth.jwt_handler import jwt_handler
from src.control_plane.hot_reload.publisher import HotReloadPublisher
from src.control_plane.hot_reload.subscriber import HotReloadSubscriber
from src.control_plane.rbac.middleware import RBACMiddleware
from src.gateway.gateway_middleware import GatewayMiddleware
from src.observability.trace_middleware import TraceMiddleware
from src.control_plane.routers.admin_router import router as admin_router
from src.control_plane.routers.agent_router import router as agent_router
from src.control_plane.routers.auth_router import router as auth_router
from src.control_plane.routers.skill_router import router as skill_router

logger = structlog.get_logger(__name__)

# ── 全局状态容器 ─────────────────────────────────────────────
_redis_client: aioredis.Redis | None = None
_hot_reload_subscriber: HotReloadSubscriber | None = None
_background_tasks: list[asyncio.Task] = []

# HITL 等待超时（分钟）：超时后自动取消，避免会话永久挂起
_HITL_TIMEOUT_MINUTES = 30
# 会话空闲超时（分钟）：超时后标记关闭，触发记忆写入
_SESSION_IDLE_TIMEOUT_MINUTES = 60


async def _hitl_watchdog(redis: aioredis.Redis) -> None:
    """
    P3 后台任务：定期扫描 Redis 中等待 HITL 响应的会话。
    超过 _HITL_TIMEOUT_MINUTES 后自动注入系统超时回复，恢复图执行。
    当前实现：基于 Redis 键 hitl:pending:{thread_id} 追踪等待会话。
    """
    while True:
        try:
            await asyncio.sleep(60)  # 每分钟扫描一次
            now = time.time()  # Unix 时间戳，与 Redis 中存储的 started_at 保持一致
            # scan_iter 增量迭代，不阻塞 Redis（替代 O(N) KEYS 命令）
            async for key in redis.scan_iter("hitl:pending:*"):
                val = await redis.get(key)
                if val:
                    import json
                    meta = json.loads(val)
                    started_at = meta.get("started_at", now)
                    elapsed_min = (now - started_at) / 60
                    if elapsed_min >= _HITL_TIMEOUT_MINUTES:
                        thread_id = key.split(":", 2)[-1]
                        await redis.delete(key)
                        logger.warning(
                            "hitl.watchdog.timeout",
                            thread_id=thread_id,
                            elapsed_min=elapsed_min,
                        )
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("hitl_watchdog.error", error=str(e))


async def _session_idle_watchdog(redis: aioredis.Redis) -> None:
    """
    P3 后台任务：定期检测空闲会话（通过 DB 查询 last_message_at）。
    超过 _SESSION_IDLE_TIMEOUT_MINUTES 的 active 会话自动标记为关闭。
    """
    while True:
        try:
            await asyncio.sleep(300)  # 每 5 分钟扫描一次
            # 延迟导入避免启动时循环依赖
            from datetime import datetime, timedelta, timezone
            from sqlalchemy import update as sa_update
            from src.db.session import AsyncSessionLocal
            from src.db.models.session import Session as SessionModel

            cutoff = datetime.now(timezone.utc) - timedelta(
                minutes=_SESSION_IDLE_TIMEOUT_MINUTES
            )
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    sa_update(SessionModel)
                    .where(
                        SessionModel.status == "active",
                        SessionModel.last_message_at < cutoff,
                    )
                    .values(status="closed")
                    .returning(SessionModel.thread_id)
                )
                closed_ids = result.scalars().all()
                await db.commit()
                if closed_ids:
                    logger.info(
                        "session_idle_watchdog.closed",
                        count=len(closed_ids),
                        thread_ids=list(closed_ids[:5]),
                    )
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("session_idle_watchdog.error", error=str(e))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """应用生命周期管理"""
    global _redis_client, _hot_reload_subscriber

    logger.info("app.startup", env=settings.app_env)

    # 初始化 Redis
    _redis_client = aioredis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
        max_connections=20,
    )
    await _redis_client.ping()
    logger.info("redis.connected", host=settings.redis_host)

    # 注入 Redis 到 JWT 处理器
    jwt_handler._redis = _redis_client

    # 启动热更新订阅器
    _hot_reload_subscriber = HotReloadSubscriber(_redis_client)

    async def on_graph_rebuild(payload: dict) -> None:
        logger.info("hot_reload.graph_rebuild", payload=payload)
        # 此处调用 graph.builder.compile_graph() 重编译
        # 延迟导入避免循环依赖
        try:
            from src.graph.builder import rebuild_graph
            await rebuild_graph()
        except Exception as e:
            logger.error("hot_reload.rebuild_failed", error=str(e))

    _hot_reload_subscriber.on("graph_rebuild", on_graph_rebuild)
    await _hot_reload_subscriber.start()

    # 初始化 Checkpointer（MemorySaver 开发用，生产建议换 FailoverCheckpointer）
    try:
        from langgraph.checkpoint.memory import MemorySaver
        from src.graph.builder import set_checkpointer
        set_checkpointer(MemorySaver())
        logger.info("checkpointer.initialized", type="MemorySaver")
    except Exception as e:
        logger.warning("checkpointer.init_skipped", reason=str(e))

    # 初始化图（延迟导入）
    try:
        from src.graph.builder import compile_graph
        await compile_graph()
        logger.info("graph.compiled")
    except Exception as e:
        logger.warning("graph.compile_skipped", reason=str(e))

    # 初始化 MCP Gateway，并将工具注册到统一工具注册表
    # MCP 工具在启动时一次性注册，不再在每次请求时懒加载
    _mcp_gateway = None
    try:
        from src.mcp.gateway import MCPGateway
        from src.graph.tools.registry import tool_registry
        _mcp_gateway = MCPGateway("mcp_servers.yaml")
        await _mcp_gateway.initialize()
        tool_registry.register_mcp(_mcp_gateway)   # 注册到统一工具注册表
        logger.info("mcp.initialized")
    except ImportError:
        logger.warning("mcp.sdk_not_installed", hint="pip install mcp>=1.0.0")
    except Exception as e:
        logger.warning("mcp.init_skipped", reason=str(e))

    # 预热 Skill 内存缓存
    try:
        from src.sandbox.interceptor import SkillInterceptor
        from src.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            await SkillInterceptor.load_cache(db)
        logger.info("skill_cache.warmed")
    except Exception as e:
        logger.warning("skill_cache.warm_skipped", reason=str(e))

    # 注册 skill_updated 热更新 handler
    async def on_skill_updated(payload: dict) -> None:
        try:
            from src.sandbox.interceptor import SkillInterceptor
            from src.db.session import AsyncSessionLocal
            async with AsyncSessionLocal() as db:
                await SkillInterceptor.load_cache(db)
            logger.info("hot_reload.skill_cache_refreshed")
        except Exception as e:
            logger.error("hot_reload.skill_reload_failed", error=str(e))

    _hot_reload_subscriber.on("skill_updated", on_skill_updated)

    def _on_bg_task_done(task: asyncio.Task) -> None:
        """后台任务完成回调：捕获并记录未处理的异常，防止静默失败。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "background_task.unhandled_exception",
                task=task.get_name(),
                error=str(exc),
                exc_info=exc,
            )

    # 启动 P3 后台监控任务
    _hitl_task = asyncio.create_task(_hitl_watchdog(_redis_client), name="hitl_watchdog")
    _hitl_task.add_done_callback(_on_bg_task_done)
    _background_tasks.append(_hitl_task)

    _idle_task = asyncio.create_task(
        _session_idle_watchdog(_redis_client), name="session_idle_watchdog"
    )
    _idle_task.add_done_callback(_on_bg_task_done)
    _background_tasks.append(_idle_task)

    logger.info("background_tasks.started", count=len(_background_tasks))

    yield

    # 关闭：取消所有后台任务
    logger.info("app.shutdown")
    for task in _background_tasks:
        task.cancel()
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
    _background_tasks.clear()

    if _hot_reload_subscriber:
        await _hot_reload_subscriber.stop()
    if _mcp_gateway:
        try:
            await _mcp_gateway.close()
        except Exception as e:
            logger.warning("mcp.close_error", error=str(e))
    if _redis_client:
        await _redis_client.aclose()


# ── FastAPI 应用 ──────────────────────────────────────────────
_API_PREFIX = "/api/v1"

app = FastAPI(
    title="AgentsLangGraph",
    description="企业级多智能体协同问答系统",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=f"{_API_PREFIX}/docs" if settings.app_env != "production" else None,
    redoc_url=f"{_API_PREFIX}/redoc" if settings.app_env != "production" else None,
    openapi_url=f"{_API_PREFIX}/openapi.json",
)

# ── 中间件 ────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    allow_headers=["Authorization", "Content-Type", "X-Trace-ID"],
)
app.add_middleware(RBACMiddleware)
app.add_middleware(GatewayMiddleware)
app.add_middleware(TraceMiddleware)

# ── 路由注册（统一 /api/v1 前缀）────────────────────────────
app.include_router(auth_router,   prefix=_API_PREFIX)
app.include_router(agent_router,  prefix=_API_PREFIX)
app.include_router(skill_router,  prefix=_API_PREFIX)
app.include_router(admin_router,  prefix=_API_PREFIX)

# 延迟注册 session 路由（依赖 graph）
try:
    from src.control_plane.routers.session_router import router as session_router
    app.include_router(session_router, prefix=_API_PREFIX)
except ImportError:
    pass

# ── 全局异常处理 ──────────────────────────────────────────────
@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled_exception", path=request.url.path, error=str(exc))
    # 生产环境不泄露内部错误（SEC-LEAK:FIX）
    if settings.app_env == "production":
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "服务器内部错误"},
        )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": str(exc)},
    )


@app.get(f"{_API_PREFIX}/health", tags=["运维"])
async def health_check() -> dict:
    return {"status": "ok", "env": settings.app_env}


# Docker/K8s 健康探针保留根路径
@app.get("/health", include_in_schema=False)
async def health_probe() -> dict:
    return {"status": "ok"}


@app.get("/api/v1/metrics", tags=["运维"], include_in_schema=settings.app_env != "production")
async def prometheus_metrics():
    """Prometheus 指标暴露端点，供 Prometheus Server scrape"""
    try:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        from fastapi.responses import Response
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
    except ImportError:
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "prometheus_client 未安装"}, status_code=501)


def _dev_server() -> None:
    """poetry run dev — 开发模式，热重载"""
    uvicorn.run(
        "src.main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        log_level="debug",
    )


def _prod_server() -> None:
    """poetry run start — 生产模式"""
    uvicorn.run(
        "src.main:app",
        host="0.0.0.0",
        port=8000,
        workers=4,
        log_level="info",
    )


if __name__ == "__main__":
    _dev_server()

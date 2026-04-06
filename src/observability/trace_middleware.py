"""
TraceID 注入中间件 — UUID4 贯穿所有节点
"""
from __future__ import annotations

import uuid

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

logger = structlog.get_logger(__name__)

_TRACE_HEADER = "X-Trace-ID"


def generate_trace_id() -> str:
    """生成 UUID4 TraceID"""
    return str(uuid.uuid4())


class TraceMiddleware(BaseHTTPMiddleware):
    """
    TraceID 注入中间件：
    1. 从请求头读取 X-Trace-ID（客户端传递）
    2. 若不存在则生成新的 UUID4
    3. 注入到 request.state.trace_id
    4. 响应头中返回 TraceID
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        trace_id = request.headers.get(_TRACE_HEADER) or generate_trace_id()

        # 注入到请求状态
        request.state.trace_id = trace_id

        # 绑定到结构化日志
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

        response = await call_next(request)

        # 响应头返回 TraceID，方便客户端排查
        response.headers[_TRACE_HEADER] = trace_id

        structlog.contextvars.clear_contextvars()
        return response

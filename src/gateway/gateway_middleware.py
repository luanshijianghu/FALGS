"""
语义安全网关中间件 — 两级过滤
"""
from __future__ import annotations

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.config import settings
from src.gateway.vector_filter import VectorFilter
from src.gateway.llm_judge import LLMJudge

logger = structlog.get_logger(__name__)

_vector_filter = VectorFilter()
_llm_judge = LLMJudge()

# 只对会话接口启用语义网关
_GATEWAY_PATHS = {"/api/v1/sessions/chat"}


class GatewayMiddleware(BaseHTTPMiddleware):
    """
    两级语义安全网关：
    1. 向量初筛（S_risk >= 0.80 → 进入第二级）
    2. LLM 精判（confidence >= 0.90 → 阻断）

    代价：仅对高风险输入调用 LLM，平均额外延迟 < 50ms
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        if path not in _GATEWAY_PATHS or request.method != "POST":
            return await call_next(request)

        try:
            # 读取请求体
            body = await request.body()
            import json
            body_data = json.loads(body) if body else {}
            user_input = body_data.get("message", "")
        except Exception:
            return await call_next(request)

        if not user_input:
            return await call_next(request)

        # 第一级：向量相似度初筛
        risk_score = await _vector_filter.score(user_input)

        if risk_score >= settings.gateway_vector_risk_threshold:
            logger.info(
                "gateway.vector_risk",
                risk_score=risk_score,
                threshold=settings.gateway_vector_risk_threshold,
            )

            # 第二级：LLM 精判
            should_block, confidence, reason = await _llm_judge.judge(user_input)

            if should_block:
                logger.warning(
                    "gateway.blocked",
                    risk_score=risk_score,
                    confidence=confidence,
                    reason=reason,
                )
                return JSONResponse(
                    status_code=400,
                    content={
                        "detail": "请求被安全网关拦截",
                        "code": "SECURITY_BLOCKED",
                    },
                )

        # 重构请求（body 已被读取，需要重建）
        async def receive():
            return {"type": "http.request", "body": body}

        request._receive = receive
        return await call_next(request)

"""
RBAC 网关预过滤中间件 — 第一层鉴权（路由级）
"""
from __future__ import annotations

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.control_plane.rbac.permissions import Permission, has_permission

# 路由 → 所需权限映射（前缀匹配）
_ROUTE_PERMISSIONS: dict[str, Permission] = {
    "/api/v1/admin":    Permission.ADMIN_ACCESS,
    "/api/v1/agents":   Permission.AGENT_READ,
    "/api/v1/skills":   Permission.SKILL_READ,
    "/api/v1/sessions": Permission.SESSION_CREATE,
}

# 不需要鉴权的公开路由
_PUBLIC_ROUTES = {
    "/api/v1/auth/login",
    "/api/v1/auth/refresh",
    "/api/v1/health",
    "/api/v1/docs",
    "/api/v1/redoc",
    "/api/v1/openapi.json",
    "/health",          # Docker/K8s 探针
}


class RBACMiddleware(BaseHTTPMiddleware):
    """
    网关预过滤中间件：
    1. 公开路由直接放行
    2. 其他路由从 request.state 取用户信息（由 JWT 中间件先填充）
    3. 按路由前缀检查最低所需权限
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        # 公开路由放行
        if any(path.startswith(pub) for pub in _PUBLIC_ROUTES):
            return await call_next(request)

        # 从 state 取用户信息（由 JWT 依赖注入填充）
        user_role = getattr(request.state, "user_role", None)
        if not user_role:
            # 未认证由具体接口的 Depends 处理，中间件不重复拦截
            return await call_next(request)

        # 权限检查
        for prefix, required_perm in _ROUTE_PERMISSIONS.items():
            if path.startswith(prefix):
                if not has_permission(user_role, required_perm):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "权限不足"},
                    )
                break

        return await call_next(request)

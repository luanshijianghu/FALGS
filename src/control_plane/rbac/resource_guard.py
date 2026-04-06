"""
资源级水平鉴权 — 第三层防护（防 IDOR）
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, status

from src.control_plane.rbac.permissions import Role


class ResourceGuard:
    """
    资源访问守卫：
    确保用户只能操作自己的资源，或具备管理员权限。

    SEC-IDOR:FIX: 所有资源操作通过此守卫校验归属权
    """

    def assert_owner_or_admin(
        self,
        current_user_id: str,
        current_role: str,
        resource_owner_id: str | uuid.UUID,
    ) -> None:
        """
        断言：当前用户是资源所有者，或是管理员。
        否则抛出 403。
        """
        if current_role == Role.ADMIN:
            return

        if str(current_user_id) != str(resource_owner_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权操作此资源",
            )

    def assert_role(self, current_role: str, required_role: Role) -> None:
        """断言用户角色不低于要求角色"""
        role_hierarchy = {Role.VIEWER: 0, Role.OPERATOR: 1, Role.ADMIN: 2}
        current_level = role_hierarchy.get(Role(current_role), -1)
        required_level = role_hierarchy.get(required_role, 999)

        if current_level < required_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"需要 {required_role.value} 角色权限",
            )


resource_guard = ResourceGuard()

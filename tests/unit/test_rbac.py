"""
单元测试 — RBAC 权限矩阵
"""
from __future__ import annotations

import pytest

from src.control_plane.rbac.permissions import Permission, Role, has_permission


class TestRBAC:
    def test_admin_has_all_permissions(self):
        for perm in Permission:
            assert has_permission("admin", perm), f"Admin 应有权限 {perm}"

    def test_viewer_limited_permissions(self):
        assert has_permission("viewer", Permission.AGENT_READ)
        assert has_permission("viewer", Permission.SESSION_CREATE)
        assert not has_permission("viewer", Permission.AGENT_WRITE)
        assert not has_permission("viewer", Permission.USER_DELETE)
        assert not has_permission("viewer", Permission.ADMIN_ACCESS)

    def test_operator_medium_permissions(self):
        assert has_permission("operator", Permission.AGENT_WRITE)
        assert has_permission("operator", Permission.SKILL_WRITE)
        assert not has_permission("operator", Permission.ADMIN_ACCESS)
        assert not has_permission("operator", Permission.USER_DELETE)

    def test_unknown_role_has_no_permissions(self):
        assert not has_permission("unknown_role", Permission.SESSION_CREATE)

    def test_invalid_role_returns_false(self):
        assert not has_permission("", Permission.AGENT_READ)


class TestResourceGuard:
    def setup_method(self):
        from src.control_plane.rbac.resource_guard import ResourceGuard
        self.guard = ResourceGuard()

    def test_admin_can_access_any_resource(self):
        """Admin 可以访问任何用户的资源（无异常）"""
        self.guard.assert_owner_or_admin(
            current_user_id="admin-id",
            current_role="admin",
            resource_owner_id="other-user-id",
        )

    def test_owner_can_access_own_resource(self):
        self.guard.assert_owner_or_admin(
            current_user_id="user-123",
            current_role="operator",
            resource_owner_id="user-123",
        )

    def test_non_owner_raises_403(self):
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            self.guard.assert_owner_or_admin(
                current_user_id="user-123",
                current_role="viewer",
                resource_owner_id="user-456",
            )
        assert exc_info.value.status_code == 403

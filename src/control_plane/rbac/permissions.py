"""
RBAC 权限矩阵 — Role + Permission 枚举
"""
from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


class Permission(str, Enum):
    # 用户管理
    USER_READ = "user:read"
    USER_WRITE = "user:write"
    USER_DELETE = "user:delete"

    # Agent 管理
    AGENT_READ = "agent:read"
    AGENT_WRITE = "agent:write"
    AGENT_DELETE = "agent:delete"

    # Skill 管理
    SKILL_READ = "skill:read"
    SKILL_WRITE = "skill:write"
    SKILL_DELETE = "skill:delete"

    # 对话
    SESSION_CREATE = "session:create"
    SESSION_READ = "session:read"

    # 管理操作
    ADMIN_ACCESS = "admin:access"
    SYSTEM_CONFIG = "system:config"


# RBAC 权限矩阵
ROLE_PERMISSIONS: dict[Role, set[Permission]] = {
    Role.ADMIN: set(Permission),  # 拥有所有权限

    Role.OPERATOR: {
        Permission.USER_READ,
        Permission.AGENT_READ,
        Permission.AGENT_WRITE,
        Permission.SKILL_READ,
        Permission.SKILL_WRITE,
        Permission.SESSION_CREATE,
        Permission.SESSION_READ,
    },

    Role.VIEWER: {
        Permission.AGENT_READ,
        Permission.SKILL_READ,
        Permission.SESSION_CREATE,
        Permission.SESSION_READ,
    },
}


def has_permission(role: str, permission: Permission) -> bool:
    """检查角色是否拥有指定权限"""
    try:
        r = Role(role)
    except ValueError:
        return False
    return permission in ROLE_PERMISSIONS.get(r, set())

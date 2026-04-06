"""
密码安全管理 — bcrypt rounds=12，防历史密码复用

bcrypt 原生限制 72 字节；对任意长度密码先做 SHA-256 → base64 预哈希（固定 44 字节），
再交给 bcrypt，确保超长密码也能安全处理。
直接使用 bcrypt 5.x 原生 API，绕过 passlib 与 bcrypt>=4 的兼容性问题。
"""
from __future__ import annotations

import base64
import hashlib

import bcrypt as _bcrypt

_ROUNDS = 12


def _pre_hash(password: str) -> bytes:
    """
    SHA-256(password) → base64 编码 → 固定 44 字节。
    解决 bcrypt 72 字节上限问题，同时不降低安全性。
    """
    digest = hashlib.sha256(password.encode("utf-8")).digest()
    return base64.b64encode(digest)


# 密码复用检查：不能与最近 N 次相同
_PASSWORD_HISTORY_COUNT = 5


class PasswordManager:
    """
    密码管理器：
    - hash: bcrypt 哈希（rounds=12，预哈希解决 72 字节限制）
    - verify: 安全比对（防时序攻击）
    - check_history: 防最近 N 次密码复用
    """

    def hash(self, password: str) -> str:
        salt = _bcrypt.gensalt(rounds=_ROUNDS)
        return _bcrypt.hashpw(_pre_hash(password), salt).decode("utf-8")

    def verify(self, plain: str, hashed: str) -> bool:
        """安全比对，返回 bool，不抛异常"""
        try:
            return _bcrypt.checkpw(_pre_hash(plain), hashed.encode("utf-8"))
        except Exception:
            return False

    def check_not_in_history(self, new_password: str, history_hashes: list[str]) -> bool:
        """
        检查新密码是否与历史中任何一条相同。
        返回 True 表示通过（新密码未被使用过）。
        """
        for old_hash in history_hashes[-_PASSWORD_HISTORY_COUNT:]:
            if self.verify(new_password, old_hash):
                return False
        return True

    def validate_complexity(self, password: str, is_privileged: bool = False) -> tuple[bool, str]:
        """
        复杂度校验（SEC-PASSWD:FIX）：
        - 普通用户：8位+，至少包含3种字符类型
        - 特权账户：16位+
        """
        min_len = 16 if is_privileged else 8
        if len(password) < min_len:
            return False, f"密码长度不能少于 {min_len} 位"

        checks = [
            any(c.isupper() for c in password),
            any(c.islower() for c in password),
            any(c.isdigit() for c in password),
            any(c in "!@#$%^&*()_+-=[]{}|;:,.<>?" for c in password),
        ]
        if sum(checks) < 3:
            return False, "密码必须包含大写字母、小写字母、数字、特殊字符中至少 3 种"

        return True, "ok"


password_manager = PasswordManager()

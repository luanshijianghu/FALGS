"""
单元测试 — JWT 认证与密码安全
"""
from __future__ import annotations

import pytest
from datetime import timedelta

from src.control_plane.auth.jwt_handler import JWTHandler
from src.control_plane.auth.password import PasswordManager


class TestJWTHandler:
    def setup_method(self):
        self.handler = JWTHandler(redis_client=None)

    def test_create_token_pair(self):
        pair = self.handler.create_token_pair("user-123", "admin")
        assert pair.access_token
        assert pair.refresh_token
        assert pair.token_type == "bearer"
        assert pair.expires_in == 15 * 60

    def test_decode_access_token(self):
        pair = self.handler.create_token_pair("user-456", "operator")
        payload = self.handler.decode_token(pair.access_token)
        assert payload.sub == "user-456"
        assert payload.role == "operator"
        assert payload.token_type == "access"

    def test_decode_refresh_token(self):
        pair = self.handler.create_token_pair("user-789", "viewer")
        payload = self.handler.decode_token(pair.refresh_token)
        assert payload.sub == "user-789"
        assert payload.token_type == "refresh"

    def test_invalid_token_raises(self):
        from jose import JWTError
        with pytest.raises(JWTError):
            self.handler.decode_token("invalid.token.here")

    def test_jti_unique_per_pair(self):
        pair1 = self.handler.create_token_pair("user-1", "admin")
        pair2 = self.handler.create_token_pair("user-1", "admin")
        p1 = self.handler.decode_token(pair1.access_token)
        p2 = self.handler.decode_token(pair2.access_token)
        assert p1.jti != p2.jti  # 每次签发的 jti 必须唯一


class TestPasswordManager:
    def setup_method(self):
        self.manager = PasswordManager()

    def test_hash_and_verify(self):
        hashed = self.manager.hash("MyP@ssword123")
        assert self.manager.verify("MyP@ssword123", hashed)
        assert not self.manager.verify("WrongPassword", hashed)

    def test_hash_not_plaintext(self):
        hashed = self.manager.hash("MyP@ssword123")
        assert hashed != "MyP@ssword123"
        assert hashed.startswith("$2b$")  # bcrypt 格式

    def test_complexity_pass(self):
        ok, msg = self.manager.validate_complexity("MyP@ssw0rd")
        assert ok, msg

    def test_complexity_fail_too_short(self):
        ok, _ = self.manager.validate_complexity("abc")
        assert not ok

    def test_complexity_fail_only_letters(self):
        ok, _ = self.manager.validate_complexity("abcdefghij")
        assert not ok

    def test_privileged_requires_16_chars(self):
        ok, _ = self.manager.validate_complexity("MyP@ss0rd", is_privileged=True)
        assert not ok  # 9 chars < 16

    def test_check_not_in_history(self):
        h1 = self.manager.hash("OldPass1!")
        h2 = self.manager.hash("OldPass2!")
        assert self.manager.check_not_in_history("NewPass3!", [h1, h2])
        assert not self.manager.check_not_in_history("OldPass1!", [h1, h2])

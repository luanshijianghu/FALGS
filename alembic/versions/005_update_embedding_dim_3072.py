"""005 - 插入 CapabilityRegistry 哨兵用户

Revision ID: 005
Revises: 004
Create Date: 2026-03-31

用途：
  CapabilityRegistry 复用 long_term_memory 表存储 Agent 能力向量，
  使用固定 user_id 00000000-0000-0000-0000-000000000001 作为哨兵账号。
  long_term_memory.user_id 有外键约束，需先在 users 表插入此系统账号。

  密码字段使用不可登录的固定哈希（60 个 x 填充），is_active=False 防止被登录。

备注：
  text-embedding-3-large 原生 3072 维，但 pgvector IVFFlat 索引限制 2000 维。
  通过 OpenAIEmbeddings(dimensions=1536) Matryoshka 降维解决，DB schema 不变。
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None

_SENTINEL_USER_ID = "00000000-0000-0000-0000-000000000001"
# 不可登录占位哈希（60 个 x，不符合 bcrypt 格式，永远无法通过密码验证）
_SENTINEL_PASSWORD_HASH = "x" * 60


def upgrade() -> None:
    op.execute(sa.text(f"""
        INSERT INTO users (id, username, email, hashed_password, role, is_active,
                           failed_login_count, created_at, updated_at)
        VALUES (
            '{_SENTINEL_USER_ID}',
            '__capability_registry__',
            '__capability_registry__@system.internal',
            '{_SENTINEL_PASSWORD_HASH}',
            'viewer',
            false,
            0,
            now(),
            now()
        )
        ON CONFLICT (id) DO NOTHING;
    """))


def downgrade() -> None:
    op.execute(sa.text(f"""
        DELETE FROM users WHERE id = '{_SENTINEL_USER_ID}';
    """))

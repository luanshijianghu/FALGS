"""008 - 新增复合索引和会话索引（提升多条件查询性能）

Revision ID: 008
Revises: 007
Create Date: 2026-04-06

用途：
  1. pgvector_store.search() 的 WHERE 子句包含：
       user_id + is_archived + memory_type + source_agent + expires_at
     多字段过滤若无复合索引，随数据量增长会退化为全表扫描。

  2. _session_idle_watchdog 每 5 分钟对 sessions 表执行：
       WHERE status='active' AND last_message_at < cutoff
     status 和 last_message_at 均无索引，需补充。

新增索引：
  long_term_memory:
    1. ix_ltm_user_archived_type  — (user_id, is_archived, memory_type)
    2. ix_ltm_user_archived_agent — (user_id, is_archived, source_agent)
    3. ix_ltm_expires_at          — expires_at 部分索引（仅非 NULL 行）
  sessions:
    4. ix_sessions_status_last_msg — (status, last_message_at) 覆盖 watchdog 查询
"""
from alembic import op
import sqlalchemy as sa


revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── long_term_memory ──────────────────────────────────────────────────────
    # 1. 用户 + 归档状态 + 记忆类型（最常用过滤组合）
    op.create_index(
        "ix_ltm_user_archived_type",
        "long_term_memory",
        ["user_id", "is_archived", "memory_type"],
    )

    # 2. 用户 + 归档状态 + 来源 Agent（Memory Race Branch 3 专用）
    op.create_index(
        "ix_ltm_user_archived_agent",
        "long_term_memory",
        ["user_id", "is_archived", "source_agent"],
    )

    # 3. 过期时间索引（加速 TTL 清理查询，仅索引非 NULL 行）
    op.create_index(
        "ix_ltm_expires_at",
        "long_term_memory",
        ["expires_at"],
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )

    # ── sessions ──────────────────────────────────────────────────────────────
    # 4. watchdog 空闲检查：WHERE status='active' AND last_message_at < cutoff
    op.create_index(
        "ix_sessions_status_last_msg",
        "sessions",
        ["status", "last_message_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_sessions_status_last_msg", table_name="sessions")
    op.drop_index("ix_ltm_expires_at", table_name="long_term_memory")
    op.drop_index("ix_ltm_user_archived_agent", table_name="long_term_memory")
    op.drop_index("ix_ltm_user_archived_type", table_name="long_term_memory")

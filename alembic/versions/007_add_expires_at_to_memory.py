"""007 - long_term_memory 表新增 expires_at 字段（TTL 过期机制）

Revision ID: 007
Revises: 006
Create Date: 2026-04-02

用途：
  为易变运维数据添加 TTL 过期机制，防止过期的资产/告警/规则信息被误用。

  TTL 策略（由写入方设置）：
    fact     → 24 小时（告警数据，状态随时变化）
    entity   → 7  天  （资产数据，主机名/IP 映射）
    context  → 3  天  （Q&A 对话上下文）
    pattern  → NULL   （用户行为模式，长期稳定）
    preference → NULL （用户偏好，长期稳定）
    lesson   → NULL   （错误学习，长期保留）

  查询时过滤：WHERE expires_at IS NULL OR expires_at > NOW()
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "long_term_memory",
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_long_term_memory_expires_at",
        "long_term_memory",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_long_term_memory_expires_at", table_name="long_term_memory")
    op.drop_column("long_term_memory", "expires_at")

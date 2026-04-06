"""006 - long_term_memory 表新增 source_agent 字段

Revision ID: 006
Revises: 005
Create Date: 2026-03-31

用途：
  支持 Memory Race Branch 3（跨 Agent 协同域）——记录每条记忆由哪个 Agent 写入，
  使 memory_strategy_selector 能够跨 Agent 召回"全局专家经验"。

  写入方：memory_agent.py 写入时附加 source_agent=state["current_agent"]
  读取方：pgvector_store.search() 通过 source_agent 过滤实现跨 Agent 检索
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "long_term_memory",
        sa.Column("source_agent", sa.String(64), nullable=True),
    )
    op.create_index(
        "ix_long_term_memory_source_agent",
        "long_term_memory",
        ["source_agent"],
    )


def downgrade() -> None:
    op.drop_index("ix_long_term_memory_source_agent", table_name="long_term_memory")
    op.drop_column("long_term_memory", "source_agent")

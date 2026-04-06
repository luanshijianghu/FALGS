"""
主执行代理静态记忆管理器

负责 system_agents/Memory.md 的读写与归档：
- append_entry()       写入新条目，达到阈值时自动归档
- read_current()       读取当前 Memory.md 全文
- search_archived()    在 pgvector 中语义检索历史归档条目
- _archive()           将 Memory.md 归档到 memory/ 目录并索引到 pgvector
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

# 路径常量
_SYSTEM_AGENTS_DIR = Path(__file__).parent.parent.parent / "system_agents"
_MEMORY_FILE = _SYSTEM_AGENTS_DIR / "Memory.md"
_MEMORY_ARCHIVE_DIR = _SYSTEM_AGENTS_DIR / "memory"

# 归档时用于 pgvector 写入的系统哨兵用户 ID（复用 capability registry 惯例）
_MASTER_USER_ID = "00000000-0000-0000-0000-000000000001"
_MASTER_AGENT = "master_agent"
_MEMORY_TYPE = "static_archive"


def _count_entries(content: str) -> int:
    """统计 Memory.md 中 ## 条目数量"""
    return len(re.findall(r"^## ", content, re.MULTILINE))


def read_current() -> str:
    """读取当前 Memory.md 全文；文件不存在时返回空字符串"""
    if not _MEMORY_FILE.exists():
        return ""
    return _MEMORY_FILE.read_text(encoding="utf-8")


async def append_entry(content: str, trigger: str = "系统判断") -> bool:
    """
    追加一条记忆条目到 Memory.md。

    Parameters
    ----------
    content : str   记录内容（结构化摘要）
    trigger : str   触发方式（"用户请求" 或 "系统判断"）

    Returns
    -------
    bool  True = 归档已触发；False = 正常追加，未触发归档
    """
    from src.config import settings

    timestamp = datetime.now().strftime("%Y-%m-%dT%H:%M")
    entry = f"\n## {timestamp} | {trigger}\n\n{content.strip()}\n"

    # 确保目录存在
    _MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    # 若文件不存在，先写入模板头
    if not _MEMORY_FILE.exists():
        _MEMORY_FILE.write_text(
            "# 主执行代理核心记忆\n\n---\n",
            encoding="utf-8",
        )

    with open(_MEMORY_FILE, "a", encoding="utf-8") as f:
        f.write(entry)

    logger.info("master_memory.appended", trigger=trigger, chars=len(content))

    # 检查是否需要归档
    current = _MEMORY_FILE.read_text(encoding="utf-8")
    if _count_entries(current) >= settings.master_memory_archive_threshold:
        await _archive(current)
        return True
    return False


async def _archive(content: str) -> None:
    """
    归档当前 Memory.md：
    1. 写入 memory/Memory-{日期}.md（若同名则追加序号）
    2. 将每个 ## 条目索引到 pgvector（source_agent=master_agent）
    3. 重置 Memory.md 为空模板
    """
    today = datetime.now().strftime("%Y-%m-%d")
    _MEMORY_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    # 避免同日期重名
    archive_path = _MEMORY_ARCHIVE_DIR / f"Memory-{today}.md"
    if archive_path.exists():
        i = 1
        while archive_path.exists():
            archive_path = _MEMORY_ARCHIVE_DIR / f"Memory-{today}-{i}.md"
            i += 1

    archive_path.write_text(content, encoding="utf-8")
    logger.info("master_memory.archived", path=str(archive_path))

    # 重置 Memory.md
    _MEMORY_FILE.write_text(
        "# 主执行代理核心记忆\n\n---\n",
        encoding="utf-8",
    )

    # 异步索引到 pgvector（失败不影响归档主流程）
    try:
        await _index_to_pgvector(content)
    except Exception as e:
        logger.warning("master_memory.index_failed", error=str(e))


async def _index_to_pgvector(content: str) -> None:
    """解析归档内容中的每个 ## 条目，逐条写入 pgvector。"""
    from src.db.session import AsyncSessionLocal
    from src.memory.pgvector_store import PGVectorMemoryStore

    # 按 ## 标题分割，保留标题行
    raw_entries = re.split(r"\n(?=## )", content.strip())
    entries = [e.strip() for e in raw_entries if e.strip().startswith("## ")]

    if not entries:
        return

    store = PGVectorMemoryStore()
    async with AsyncSessionLocal() as db:
        for entry in entries:
            try:
                await store.write(
                    db=db,
                    user_id=_MASTER_USER_ID,
                    content=entry,
                    memory_type=_MEMORY_TYPE,
                    source_agent=_MASTER_AGENT,
                )
            except Exception as e:
                logger.warning("master_memory.entry_index_failed", error=str(e))

    logger.info("master_memory.indexed", count=len(entries))


async def search_archived(query: str, top_k: int = 3) -> list[dict]:
    """
    在 pgvector 中语义检索历史归档条目（source_agent=master_agent）。

    Returns list of memory dicts with keys: content, memory_type, similarity, ...
    """
    try:
        from src.db.session import AsyncSessionLocal
        from src.memory.pgvector_store import PGVectorMemoryStore

        store = PGVectorMemoryStore()
        async with AsyncSessionLocal() as db:
            return await store.search(
                db=db,
                user_id=_MASTER_USER_ID,
                query=query,
                top_k=top_k,
                source_agent=_MASTER_AGENT,
            )
    except Exception as e:
        logger.warning("master_memory.search_failed", error=str(e))
        return []

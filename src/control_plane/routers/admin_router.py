"""
管理员路由 — /admin
新增端点：
  GET  /admin/agents/files              — 列出文件系统中的 Agent 定义
  PATCH /admin/agents/{name}/deactivate — 停用 Agent（DB + 热更新）
  PATCH /admin/agents/{name}/activate   — 启用 Agent（DB + 热更新）
  POST /admin/skills/sync               — 将 skills/*/skill.py 同步至 DB
  POST /admin/agents/sync               — 将 agents/*.md 同步至 DB
"""
from __future__ import annotations

from pathlib import Path

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models.agent import AgentRegistry
from src.db.models.skill import SkillRegistry
from src.db.models.user import User
from src.db.session import get_db
from src.dependencies import AdminUser, DB

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["管理员"])

# 项目根目录
_PROJECT_ROOT = Path(__file__).parent.parent.parent.parent


async def _get_publisher():
    """获取 HotReloadPublisher（从 main 全局 Redis 客户端）"""
    try:
        from src.main import _redis_client
        from src.control_plane.hot_reload.publisher import HotReloadPublisher
        if _redis_client is not None:
            return HotReloadPublisher(_redis_client)
    except Exception:
        pass
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 原有端点
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/stats")
async def system_stats(
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """系统统计信息（仅管理员）"""
    user_count = await db.scalar(select(func.count()).select_from(User))
    agent_count = await db.scalar(
        select(func.count()).select_from(AgentRegistry).where(AgentRegistry.is_active == True)
    )
    skill_count = await db.scalar(
        select(func.count()).select_from(SkillRegistry).where(SkillRegistry.is_active == True)
    )
    return {
        "users": user_count,
        "active_agents": agent_count,
        "active_skills": skill_count,
    }


@router.get("/sandbox/status")
async def sandbox_status(current_user: AdminUser) -> dict:
    """
    查询沙箱并发状态（运维监控）。
    返回当前活跃容器数、排队等候数、最大并发容量。
    """
    from src.sandbox.executor import DockerSandboxExecutor
    return DockerSandboxExecutor.status()


@router.post("/graph/rebuild")
async def trigger_graph_rebuild(current_user: AdminUser) -> dict:
    """触发 LangGraph 图重编译（蓝绿热更新）"""
    publisher = await _get_publisher()
    if publisher:
        await publisher.publish_graph_rebuild()
    return {"message": "图重编译信号已发送"}


# ─────────────────────────────────────────────────────────────────────────────
# 新增端点：Agent 文件管理
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/agents/files")
async def list_agent_files(current_user: AdminUser) -> dict:
    """
    列出 agents/*.md 中所有已定义的 Agent（含元数据）。
    此接口直接读取文件系统，不依赖 DB。
    """
    from src.agent_loader import load_all_agents

    agents_dir = _PROJECT_ROOT / "agents"
    configs = load_all_agents(agents_dir)

    return {
        "agents": [
            {
                "name": cfg.name,
                "display_name": cfg.display_name,
                "route_key": cfg.route_key,
                "description": cfg.description,
                "temperature": cfg.temperature,
                "max_memory_context": cfg.max_memory_context,
                "allowed_roles": cfg.allowed_roles,
                "allowed_skills": cfg.allowed_skills,
                "collaboration_partners": cfg.collaboration_partners,
            }
            for cfg in configs.values()
        ],
        "total": len(configs),
        "agents_dir": str(agents_dir),
    }


@router.post("/agents/sync")
async def sync_agents_from_files(
    current_user: AdminUser,
    db: DB,
) -> dict:
    """
    将 agents/*.md 文件内容 upsert 至 DB（agents_registry 表）。
    新增：is_active=True；更新：不覆盖 is_active（保留管理员手动停用的状态）。
    """
    from src.agent_loader import load_all_agents
    from src.control_plane.registry.agent_registry import AgentRegistryService

    agents_dir = _PROJECT_ROOT / "agents"
    configs = load_all_agents(agents_dir)

    if not configs:
        return {"message": "未找到任何 Agent 定义文件", "created": [], "updated": []}

    service = AgentRegistryService()
    result = await service.sync_from_files(
        db,
        [
            {
                "name": cfg.name,
                "display_name": cfg.display_name,
                "system_prompt": cfg.system_prompt,
                "allowed_roles": cfg.allowed_roles,
            }
            for cfg in configs.values()
        ],
    )
    await db.commit()

    logger.info(
        "admin.agents.synced",
        created=result["created"],
        updated=result["updated"],
    )
    return {
        "message": f"同步完成：新增 {len(result['created'])} 个，更新 {len(result['updated'])} 个",
        "created": result["created"],
        "updated": result["updated"],
    }


@router.patch("/agents/{name}/deactivate")
async def deactivate_agent(
    name: str,
    current_user: AdminUser,
    db: DB,
) -> dict:
    """
    停用 Agent（DB 写 is_active=False）并触发图热更新。
    停用后 Supervisor 将无法路由到该 Agent。
    """
    from src.control_plane.registry.agent_registry import AgentRegistryService

    service = AgentRegistryService()
    ok = await service.deactivate(db, name)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{name}' 不存在或已停用",
        )
    await db.commit()

    # 触发图热更新
    publisher = await _get_publisher()
    if publisher:
        await publisher.publish_graph_rebuild()

    logger.info("admin.agent.deactivated", name=name, operator=current_user.username)
    return {"message": f"Agent '{name}' 已停用，图热更新信号已发送"}


@router.patch("/agents/{name}/activate")
async def activate_agent(
    name: str,
    current_user: AdminUser,
    db: DB,
) -> dict:
    """
    重新启用 Agent（DB 写 is_active=True）并触发图热更新。
    若 DB 中不存在该 Agent，建议先调用 POST /admin/agents/sync 同步文件。
    """
    from src.control_plane.registry.agent_registry import AgentRegistryService

    service = AgentRegistryService()
    ok = await service.activate(db, name)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{name}' 不存在，请先调用 POST /admin/agents/sync 同步文件",
        )
    await db.commit()

    # 触发图热更新
    publisher = await _get_publisher()
    if publisher:
        await publisher.publish_graph_rebuild()

    logger.info("admin.agent.activated", name=name, operator=current_user.username)
    return {"message": f"Agent '{name}' 已启用，图热更新信号已发送"}


# ─────────────────────────────────────────────────────────────────────────────
# 新增端点：Skill 文件同步
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/skills/sync")
async def sync_skills_from_files(
    current_user: AdminUser,
    db: DB,
) -> dict:
    """
    扫描 skills/*/SKILL.md，将元数据 upsert 至 skills_registry（不写 code）。
    同步完成后发布 skill_updated 热更新事件，触发 SkillInterceptor 重载缓存。
    """
    import re

    import yaml as _yaml
    from sqlalchemy import select as sa_select

    skills_dir = _PROJECT_ROOT / "skills"
    if not skills_dir.exists():
        return {"message": "skills/ 目录不存在", "synced": []}

    # 支持的脚本扩展名（与 interceptor 保持一致）
    _SCRIPT_EXTENSIONS = (".py", ".sh")

    synced: list[str] = []
    errors: list[dict] = []
    warnings: list[dict] = []
    synced_versions: dict[str, int] = {}

    for skill_dir in sorted(skills_dir.iterdir()):
        if not skill_dir.is_dir():
            continue

        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue

        try:
            # 解析 SKILL.md YAML front matter
            md_content = skill_md.read_text(encoding="utf-8")
            meta: dict = {}
            fm_match = re.match(r"^---\s*\n(.*?)\n---", md_content, re.DOTALL)
            if fm_match:
                try:
                    meta = _yaml.safe_load(fm_match.group(1)) or {}
                except Exception:
                    meta = {}

            skill_name = meta.get("name") or skill_dir.name
            allowed_modules = meta.get("allowed_modules") or ["json"]
            timeout_seconds = int(meta.get("timeout_seconds") or 10)
            mem_limit_mb = int(meta.get("mem_limit_mb") or 256)
            display_name = meta.get("display_name") or skill_name

            # 检查 scripts/ 目录下是否存在可执行脚本（.py 或 .sh）
            scripts_dir = skill_dir / "scripts"
            has_script = scripts_dir.exists() and any(
                scripts_dir.glob(f"*{ext}") for ext in _SCRIPT_EXTENSIONS
            )
            if not has_script:
                warnings.append({
                    "skill": skill_name,
                    "reason": f"skills/{skill_name}/scripts/ 下未找到 .py 或 .sh 脚本，"
                              "元数据已同步但沙箱执行时将失败",
                })
                logger.warning(
                    "admin.skill.no_script",
                    name=skill_name,
                    expected_dir=str(scripts_dir),
                )

            # upsert 元数据（不写 code）
            result = await db.execute(
                sa_select(SkillRegistry).where(SkillRegistry.name == skill_name)
            )
            existing = result.scalar_one_or_none()

            if existing is not None:
                existing.allowed_modules = allowed_modules
                existing.timeout_seconds = timeout_seconds
                existing.mem_limit_mb = mem_limit_mb
                existing.version = existing.version + 1
                new_version = existing.version
                logger.info("admin.skill.updated", name=skill_name, version=new_version)
            else:
                new_skill = SkillRegistry(
                    name=skill_name,
                    description=display_name,
                    allowed_modules=allowed_modules,
                    timeout_seconds=timeout_seconds,
                    mem_limit_mb=mem_limit_mb,
                )
                db.add(new_skill)
                new_version = 1
                logger.info("admin.skill.created", name=skill_name)

            synced.append(skill_name)
            synced_versions[skill_name] = new_version

        except Exception as e:
            logger.error("admin.skill.sync_error", dir=skill_dir.name, error=str(e))
            errors.append({"skill": skill_dir.name, "error": str(e)})

    await db.commit()

    # 发布 skill_updated 热更新事件，触发所有实例重载内存缓存
    publisher = await _get_publisher()
    if publisher:
        for skill_name in synced:
            await publisher.publish_skill_update(
                skill_name=skill_name,
                new_version=synced_versions[skill_name],
            )

    return {
        "message": f"同步完成：共同步 {len(synced)} 个 Skill 元数据",
        "synced": synced,
        "warnings": warnings,
        "errors": errors,
    }

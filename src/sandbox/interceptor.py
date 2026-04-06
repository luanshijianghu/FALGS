"""
SkillInterceptor — 内存缓存元数据 + 文件系统脚本查找

优化说明：
1. [安全] skill_name 路径遍历防护：仅允许 [a-zA-Z0-9_-] 字符
2. [安全] 彻底移除 db 参数（原来是 None 占位，现在类型诚实）
3. [性能] 脚本内容在 load_cache() 时一次性读入缓存，intercept() 零磁盘 I/O
4. [兼容] 支持 .py / .sh / .js 脚本（优先级 .py > .sh > .js）
5. [接口] intercept() 返回 5-元组，新增 script_ext 供 executor 选择运行器
6. [WAM]  新增 risk_level / simulation_hints，从 SKILL.md front matter 解析，
          供 Simulator 推演节点判断是否需要预推演
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import structlog
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from src.sandbox.schemas import SkillInput

logger = structlog.get_logger(__name__)

# 项目根目录：src/sandbox/interceptor.py → 3 级向上
_PROJECT_ROOT = Path(__file__).parent.parent.parent

# Skill 名称白名单正则：只允许字母、数字、下划线、连字符（路径遍历防护）
_VALID_SKILL_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")

# 支持的脚本扩展名，优先级从高到低
_SCRIPT_EXTENSIONS = (".py", ".sh", ".js")

# 需要 WAM Simulator 推演的风险等级集合
SIMULATOR_RISK_LEVELS = frozenset({"high", "critical"})


@dataclass
class _SkillMeta:
    name: str
    allowed_modules: list[str]
    timeout_seconds: int
    mem_limit_mb: int
    script_path: Optional[Path]    # 脚本文件路径（调试用）
    script_ext: str                # ".py" | ".sh" | ".js" | ""（未找到脚本时为空字符串）
    script_content: Optional[str]  # 脚本内容（启动时预读，零运行时 I/O）
    # ── WAM Simulator 推演字段 ──────────────────────────────────
    risk_level: str = "low"        # low / medium / high / critical
    simulation_hints: str = ""     # 给推演 LLM 的上下文提示（风险点描述、副作用说明等）
    # ── RBAC 角色白名单 ──────────────────────────────────────────
    allowed_roles: list = field(default_factory=list)  # 空列表=全部角色可调用


class SkillInterceptor:
    """
    技能拦截器（文件系统版）：
    1. 从类级别内存缓存获取技能元数据和脚本内容
    2. 支持 .py / .sh 两种脚本格式（.py 优先）
    3. 文件系统脚本是版本控制的可信代码，跳过 AST 验证
    4. 脚本内容在 load_cache() 预热时一次性读入，intercept() 零磁盘 I/O
    """

    # 类级别共享缓存：skill_name → _SkillMeta
    _cache: dict[str, _SkillMeta] = {}

    @classmethod
    def _parse_skill_md_extras(cls, skill_name: str) -> tuple[str, str, list]:
        """
        从 skills/{skill_name}/SKILL.md 的 YAML front matter 中提取
        risk_level、simulation_hints 和 allowed_roles 字段。

        返回: (risk_level, simulation_hints, allowed_roles)
        未找到文件或字段时返回默认值 ("low", "", [])。
        路径遍历防护：skill_name 已经过白名单校验。
        """
        skill_md = _PROJECT_ROOT / "skills" / skill_name / "SKILL.md"
        if not skill_md.exists():
            return "low", "", []
        try:
            content = skill_md.read_text(encoding="utf-8")
            fm_match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
            if not fm_match:
                return "low", "", []
            meta = yaml.safe_load(fm_match.group(1)) or {}
            risk_level = str(meta.get("risk_level", "low")).lower()
            if risk_level not in ("low", "medium", "high", "critical"):
                risk_level = "low"
            simulation_hints = str(meta.get("simulation_hints", ""))
            raw_roles = meta.get("allowed_roles") or []
            allowed_roles = [str(r) for r in raw_roles] if isinstance(raw_roles, list) else []
            return risk_level, simulation_hints, allowed_roles
        except Exception as e:
            logger.warning(
                "interceptor.skill_md_parse_failed",
                name=skill_name,
                error=str(e),
            )
            return "low", "", []

    @classmethod
    def _find_script(cls, skill_name: str) -> tuple[Optional[Path], str]:
        """
        在 skills/{skill_name}/scripts/ 下查找脚本文件。

        返回: (path, ext) — 优先 .py，其次 .sh；未找到则 (None, "")
        路径遍历防护：skill_name 必须通过白名单正则校验。
        """
        if not _VALID_SKILL_NAME.match(skill_name):
            logger.error(
                "interceptor.invalid_skill_name",
                name=skill_name,
                reason="名称含非法字符，已拒绝（路径遍历防护）",
            )
            return None, ""

        scripts_dir = _PROJECT_ROOT / "skills" / skill_name / "scripts"
        if not scripts_dir.exists():
            return None, ""

        for ext in _SCRIPT_EXTENSIONS:
            files = sorted(scripts_dir.glob(f"*{ext}"))
            if files:
                return files[0], ext

        return None, ""

    @classmethod
    def _load_meta_from_skill_md(cls, skill_name: str) -> Optional[_SkillMeta]:
        """
        直接从 skills/{skill_name}/skill.md 的 YAML front matter 构造 _SkillMeta。
        脚本不存在时返回 None（无法执行，跳过）。
        """
        if not _VALID_SKILL_NAME.match(skill_name):
            return None

        script_path, script_ext = cls._find_script(skill_name)
        if script_path is None:
            return None

        try:
            script_content = script_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(
                "interceptor.script_read_failed",
                name=skill_name,
                path=str(script_path),
                error=str(e),
            )
            return None

        # 从 SKILL.md（大写优先）或 skill.md front matter 解析元数据
        skill_md = _PROJECT_ROOT / "skills" / skill_name / "SKILL.md"
        if not skill_md.exists():
            skill_md = _PROJECT_ROOT / "skills" / skill_name / "skill.md"
        meta: dict = {}
        if skill_md.exists():
            try:
                content = skill_md.read_text(encoding="utf-8")
                fm_match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
                if fm_match:
                    meta = yaml.safe_load(fm_match.group(1)) or {}
            except Exception:
                pass

        allowed_modules = meta.get("allowed_modules") or ["json"]
        timeout_seconds = int(meta.get("timeout_seconds") or 10)
        mem_limit_mb = int(meta.get("mem_limit_mb") or 256)
        risk_level = str(meta.get("risk_level", "low")).lower()
        if risk_level not in ("low", "medium", "high", "critical"):
            risk_level = "low"
        simulation_hints = str(meta.get("simulation_hints") or "")
        raw_roles = meta.get("allowed_roles") or []
        allowed_roles = [str(r) for r in raw_roles] if isinstance(raw_roles, list) else []

        return _SkillMeta(
            name=skill_name,
            allowed_modules=allowed_modules,
            timeout_seconds=timeout_seconds,
            mem_limit_mb=mem_limit_mb,
            script_path=script_path,
            script_ext=script_ext,
            script_content=script_content,
            risk_level=risk_level,
            simulation_hints=simulation_hints,
            allowed_roles=allowed_roles,
        )

    @classmethod
    async def load_cache(cls, db: AsyncSession) -> None:
        """
        从 DB 加载所有活跃技能的元数据，同时扫描文件系统并预读脚本内容。
        启动时预热调用一次；skill_updated 热更新事件通过 reload_cache 触发刷新。

        降级策略：DB 中未注册但文件系统存在的 Skill（有 skill.md + 脚本）会
        自动从 skill.md front matter 读取元数据加入缓存，无需手动 sync。
        """
        from src.control_plane.registry.skill_registry import SkillRegistryService

        skills = await SkillRegistryService().list_active(db)
        new_cache: dict[str, _SkillMeta] = {}

        for s in skills:
            script_path, script_ext = cls._find_script(s.name)
            script_content: Optional[str] = None
            if script_path is not None:
                try:
                    script_content = script_path.read_text(encoding="utf-8")
                except OSError as e:
                    logger.warning(
                        "interceptor.script_read_failed",
                        name=s.name,
                        path=str(script_path),
                        error=str(e),
                    )

            # 从 SKILL.md front matter 解析 WAM Simulator 字段 + RBAC 角色白名单
            risk_level, simulation_hints, allowed_roles = cls._parse_skill_md_extras(s.name)

            new_cache[s.name] = _SkillMeta(
                name=s.name,
                allowed_modules=s.allowed_modules or ["json"],
                timeout_seconds=s.timeout_seconds or 10,
                mem_limit_mb=s.mem_limit_mb or 256,
                script_path=script_path,
                script_ext=script_ext,
                script_content=script_content,
                risk_level=risk_level,
                simulation_hints=simulation_hints,
                allowed_roles=allowed_roles,
            )

        # ── 文件系统降级：扫描 skills/ 目录，补充 DB 中未注册的 Skill ──────
        skills_root = _PROJECT_ROOT / "skills"
        if skills_root.exists():
            for skill_dir in sorted(skills_root.iterdir()):
                if not skill_dir.is_dir():
                    continue
                skill_name = skill_dir.name
                if skill_name in new_cache:
                    continue   # DB 已有，DB 元数据优先
                fs_meta = cls._load_meta_from_skill_md(skill_name)
                if fs_meta is not None:
                    new_cache[skill_name] = fs_meta
                    logger.info(
                        "skill_cache.fs_fallback",
                        name=skill_name,
                        hint="Skill 未入库，已从 skill.md 自动加载，建议调用 /admin/skills/sync 写入 DB",
                    )

        cls._cache = new_cache
        logger.info(
            "skill_cache.loaded",
            count=len(cls._cache),
            with_script=sum(1 for m in cls._cache.values() if m.script_content),
            missing_script=sum(1 for m in cls._cache.values() if not m.script_content),
        )

    # 热更新 alias
    reload_cache = load_cache

    async def intercept(
        self,
        skill_input: SkillInput,
    ) -> tuple[str, list[str], int, int, str] | None:
        """
        从内存缓存获取脚本内容和元数据（零磁盘 I/O）。

        返回: (script_content, allowed_modules, timeout_seconds, mem_limit_mb, script_ext)
              或 None（技能未注册 / 无脚本文件）
        """
        meta = self._cache.get(skill_input.skill_name)
        if not meta:
            logger.warning(
                "interceptor.skill_not_in_cache",
                name=skill_input.skill_name,
                hint="请调用 POST /admin/skills/sync 同步后等待热更新",
            )
            return None

        if meta.script_content is None:
            logger.warning(
                "interceptor.script_not_found",
                name=skill_input.skill_name,
                expected_dir=str(
                    _PROJECT_ROOT / "skills" / skill_input.skill_name / "scripts"
                ),
                supported_exts=list(_SCRIPT_EXTENSIONS),
            )
            return None

        # 文件系统脚本是版本控制的可信代码，跳过 AST 验证
        return (
            meta.script_content,
            meta.allowed_modules,
            meta.timeout_seconds,
            meta.mem_limit_mb,
            meta.script_ext,
        )

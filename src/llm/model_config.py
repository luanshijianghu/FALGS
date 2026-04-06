"""
LLM 模型配置加载器

读取 llm_models.yaml，解析为 ModelConfig 列表 + node_models 映射。
工厂和节点通过本模块获取配置，不直接读取文件。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
import yaml

logger = structlog.get_logger(__name__)

_DEFAULT_YAML = "llm_models.yaml"


@dataclass
class ModelConfig:
    """单个 LLM 模型的完整配置。"""
    name: str
    provider: str
    model: str
    api_key_value: str = ""       # 直接写入的 Key 值（优先）
    api_key_env: str = ""         # 环境变量名（次优先，向后兼容）
    base_url: str = ""
    context_window: int = 128_000
    price_input_per_1m: float = 0.0
    price_output_per_1m: float = 0.0
    # Extended Thinking（自适应思考深度）
    # 0 = 禁用；> 0 = 最大思考 Token 预算（当前步骤复杂度越高，预算越接近此上限）
    # 仅对支持 Extended Thinking 的模型生效（如 claude-sonnet-4-6 / claude-opus-4-x）
    thinking_budget_max: int = 0

    @property
    def api_key(self) -> str:
        """
        API Key 读取优先级：
          1. api_key（yaml 直接写值）
          2. api_key_env 指定的环境变量
          3. 兜底 LLM_API_KEY 环境变量
        """
        if self.api_key_value:
            return self.api_key_value
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "")
            if val:
                return val
        return os.environ.get("LLM_API_KEY", "")


@dataclass
class TierHealthConfig:
    """档位健康管理参数（来自 llm_models.yaml auto.tier_health）。"""
    enabled: bool = True
    fail_window_seconds: int = 600    # 滑动窗口长度（秒），窗口内累计权重超阈值触发降级
    fail_threshold: int = 5           # 触发降级的累计失败权重
    degrade_ttl_seconds: int = 1800   # 降级持续时间（秒），到期自动恢复


@dataclass
class LLMModelsConfig:
    """完整的 llm_models.yaml 解析结果。"""
    models: list[ModelConfig] = field(default_factory=list)
    node_models: dict[str, str | int] = field(default_factory=dict)
    escalate_on_retry: bool = True
    complexity_thresholds: list[float] = field(default_factory=list)
    tier_health: TierHealthConfig = field(default_factory=TierHealthConfig)


def load_llm_models_config(path: str | Path | None = None) -> LLMModelsConfig:
    """
    加载 llm_models.yaml。

    找不到文件时返回空配置（factory 会自动 fallback 到 settings）。
    """
    yaml_path = Path(path or _DEFAULT_YAML)
    if not yaml_path.is_absolute():
        # 相对路径：先相对于进程 cwd，再相对于项目根（本文件上三级）
        cwd_path = Path.cwd() / yaml_path
        root_path = Path(__file__).parent.parent.parent / yaml_path
        yaml_path = cwd_path if cwd_path.exists() else root_path

    if not yaml_path.exists():
        logger.info(
            "llm_models.yaml 不存在，使用 .env 单模型配置",
            path=str(yaml_path),
        )
        return LLMModelsConfig()

    try:
        raw: dict[str, Any] = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        logger.warning("llm_models.yaml 解析失败，fallback 到 .env 配置", error=str(e))
        return LLMModelsConfig()

    # ── 解析 models 列表 ──────────────────────────────────────────────────
    models: list[ModelConfig] = []
    for item in raw.get("models") or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name", "")
        provider = item.get("provider", "")
        model = item.get("model", "")
        if not (name and provider and model):
            logger.warning("llm_models.yaml: 跳过不完整的模型条目", entry=item)
            continue
        models.append(ModelConfig(
            name=name,
            provider=provider,
            model=model,
            api_key_value=str(item.get("api_key", "") or ""),
            api_key_env=str(item.get("api_key_env", "") or ""),
            base_url=item.get("base_url", ""),
            context_window=int(item.get("context_window", 128_000)),
            price_input_per_1m=float(item.get("price_input_per_1m", 0.0)),
            price_output_per_1m=float(item.get("price_output_per_1m", 0.0)),
            thinking_budget_max=int(item.get("thinking_budget_max", 0)),
        ))

    # ── 解析 node_models ─────────────────────────────────────────────────
    node_models: dict[str, str | int] = {}
    for node, tier in (raw.get("node_models") or {}).items():
        node_models[str(node)] = tier  # tier 可能是 str(name) 或 int(index)

    # ── 解析 auto 参数 ────────────────────────────────────────────────────
    auto = raw.get("auto") or {}
    escalate_on_retry = bool(auto.get("escalate_on_retry", True))
    thresholds_raw = auto.get("complexity_thresholds") or []
    complexity_thresholds = [float(t) for t in thresholds_raw]

    # ── 解析 tier_health ──────────────────────────────────────────────────
    th_raw = auto.get("tier_health") or {}
    tier_health = TierHealthConfig(
        enabled=bool(th_raw.get("enabled", True)),
        fail_window_seconds=int(th_raw.get("fail_window_seconds", 600)),
        fail_threshold=int(th_raw.get("fail_threshold", 5)),
        degrade_ttl_seconds=int(th_raw.get("degrade_ttl_seconds", 1800)),
    )

    logger.info(
        "llm_models.yaml 加载完成",
        models=[m.name for m in models],
        node_models=node_models,
    )
    return LLMModelsConfig(
        models=models,
        node_models=node_models,
        escalate_on_retry=escalate_on_retry,
        complexity_thresholds=complexity_thresholds,
        tier_health=tier_health,
    )

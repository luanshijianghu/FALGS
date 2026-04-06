"""
应用全局配置 — 使用 Pydantic BaseSettings
所有密钥字段使用 SecretStr 保护，防止日志泄露
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import List

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── 应用基础 ────────────────────────────────────────────────
    app_env: str = "development"
    app_secret_key: SecretStr = SecretStr("change-me-in-production")
    log_level: str = "INFO"
    cors_origins: List[str] = ["http://localhost:3000"]

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: str | list) -> list:
        if isinstance(v, str):
            return json.loads(v)
        return v

    # ── PostgreSQL ──────────────────────────────────────────────
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "agents_db"
    postgres_user: str = "agents_user"
    postgres_password: SecretStr = SecretStr("change-me")

    @property
    def database_url(self) -> str:
        pwd = self.postgres_password.get_secret_value()
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{pwd}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def sync_database_url(self) -> str:
        """Alembic 迁移用同步 URL"""
        pwd = self.postgres_password.get_secret_value()
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{pwd}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # ── Redis ───────────────────────────────────────────────────
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: SecretStr = SecretStr("change-me")
    redis_db: int = 0

    @property
    def redis_url(self) -> str:
        pwd = self.redis_password.get_secret_value()
        return f"redis://:{pwd}@{self.redis_host}:{self.redis_port}/{self.redis_db}"

    # ── JWT ─────────────────────────────────────────────────────
    jwt_secret_key: SecretStr = SecretStr("change-me-jwt-secret-must-be-64-chars-minimum-for-hs256")
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 1440   # 24 小时
    jwt_refresh_token_expire_days: int = 30        # 30 天

    # ── LLM 统一配置 ─────────────────────────────────────────────
    # 填写以下配置后系统直接使用对应模型，无主备切换逻辑
    #
    # LLM_PROVIDER  : anthropic | openai
    #                 openai 同时兼容任何 OpenAI-compatible 接口
    #                 （Gemini / Azure OpenAI / Ollama / 国内中转等）
    # LLM_API_KEY   : 对应服务的 API Key
    # LLM_MODEL     : 模型名称，如 claude-opus-4-6 / gpt-4o / gemini-2.0-flash
    # LLM_BASE_URL  : 自定义 API 地址，留空使用官方默认地址
    #                 Gemini 兼容示例：https://generativelanguage.googleapis.com/v1beta/openai
    # LLM_CONTEXT_WINDOW    : 模型上下文窗口（Token 数），用于上下文裁剪
    # LLM_PRICE_INPUT_PER_1M  : 输入 Token 单价（USD/百万 Token）
    # LLM_PRICE_OUTPUT_PER_1M : 输出 Token 单价（USD/百万 Token）
    llm_provider: str = "anthropic"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "claude-opus-4-6"
    llm_base_url: str = ""
    llm_context_window: int = 200_000
    llm_price_input_per_1m: float = 15.0
    llm_price_output_per_1m: float = 75.0

    # ── Docker 沙箱 ──────────────────────────────────────────────
    docker_host: str = "unix:///var/run/docker.sock"
    sandbox_image: str = "agents-skill-base:latest"
    sandbox_memory_mb: int = 256
    sandbox_timeout_seconds: int = 10
    sandbox_shell_timeout_seconds: int = 120  # execute_command 专用超时（安装/浏览器类命令耗时较长）
    sandbox_network: str = "none"

    # 是否启用 Docker 沙箱隔离。
    # True  — execute_command 和无本地脚本的 skill 在 Docker 容器内隔离执行（推荐生产）。
    # False — 所有执行直接在当前进程所在主机上运行（开发/无 Docker 环境使用）。
    # 注意：False 时失去容器级别的网络/文件系统隔离，仅适用于受信任的内部环境。
    sandbox_enabled: bool = True

    # 是否允许 Agent 通过 execute_command 工具执行任意 shell 命令。
    # True  — Agent 可调用 execute_command（sandbox_enabled=True 时在 Docker 内执行）。
    # False — 仅允许调用预定义 Skill 脚本（call_skill），禁止任意命令执行。
    # 默认关闭（最小权限原则）；生产环境须显式开启并确认沙箱安全策略。
    sandbox_allow_shell_command: bool = False

    # ── Langfuse ────────────────────────────────────────────────
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_host: str = "https://cloud.langfuse.com"

    # ── LangGraph ───────────────────────────────────────────────
    langgraph_recursion_limit: int = 15
    langgraph_max_retry: int = 3

    # ── A2A 协作 ────────────────────────────────────────────────
    a2a_sub_timeout: int = 120       # 单个子 Agent 调用超时（秒）
    a2a_max_depth: int = 3           # A2A 最大调用深度（防递归溢出）
    a2a_max_concurrent: int = 3      # 并行子 Agent 最大并发数（信号量）

    # ── Token 兜底 ───────────────────────────────────────────────
    token_max: int = 128_000

    # ── Mem0 结构化记忆管道 ──────────────────────────────────────
    # 相似度 >= skip 时认为完全重复，跳过写入
    mem0_skip_similarity: float = 0.96
    # 相似度 >= update 时更新已有记忆而非新增
    mem0_update_similarity: float = 0.88
    # 最大单次提取记忆数
    mem0_max_extracted: int = 5

    # ── 内存路由缓存大小 ─────────────────────────────────────────
    supervisor_route_cache_size: int = 512
    a2a_result_cache_size: int = 256

    # ── 速率限制 ────────────────────────────────────────────────
    rate_limit_requests_per_minute: int = 60
    rate_limit_burst: int = 10

    # ── 安全网关 ────────────────────────────────────────────────
    gateway_vector_risk_threshold: float = 0.80
    gateway_llm_confidence_threshold: float = 0.90

    # ── 记忆系统 & Embedding ────────────────────────────────────
    memory_embedding_dim: int = 1536
    memory_ivf_lists: int = 100
    memory_search_probes: int = 10
    # Embedding 使用 OpenAI-compatible 接口（text-embedding-3-small 等）
    # EMBEDDING_API_KEY 留空时自动复用 LLM_API_KEY（适合 openai provider）
    # EMBEDDING_BASE_URL 留空时复用 LLM_BASE_URL
    embedding_model: str = "text-embedding-3-small"
    embedding_api_key: SecretStr = SecretStr("")
    embedding_base_url: str = ""

    # ── 动态编排器（Layer 2）────────────────────────────────────
    # Supervisor 置信度低于此阈值时触发动态编排器（能力语义搜索 + 负载均衡调度）
    dynamic_orchestrator_confidence_threshold: float = 0.4
    # False = 禁用动态编排器，Supervisor 低置信度时直接降级到默认 Agent
    dynamic_orchestrator_enabled: bool = True

    # ── MCP 微观协商（Layer 3）──────────────────────────────────
    # 是否在 A2A 协调器调度前启用子 Agent 预飞行协商
    mcp_negotiation_enabled: bool = True
    # 协商最大轮数（每轮 = 一次 LLM 推理，轮数超限强制使用原始任务分配）
    mcp_negotiation_max_rounds: int = 3
    # 协商总超时（秒）；超时后使用原始任务分配，不阻塞主流程
    mcp_negotiation_timeout: float = 15.0

    # ── Memory Race（记忆竞速）──────────────────────────────────
    # 总开关：False = 完全关闭记忆竞速，回退到常规单路径记忆检索
    memory_race_enabled: bool = True
    # 竞速分支数（2 = Recent+LongTerm，3 = 加 CrossAgent）
    memory_race_n: int = 3
    # 触发门控：agent_confidence < 此阈值时才考虑启用竞速
    memory_race_confidence_threshold: float = 0.8
    # AdaptiveSemaphore 队列积压阈值：超出时将 N 降级为 1（旁路模式）
    memory_race_sem_degrade_threshold: int = 20
    # Branch 1 近期局部记忆的时间窗口（天）
    memory_race_recent_days: int = 7
    # 各分支 top_k 检索条数
    memory_race_top_k: int = 5

    # ── 主执行代理记忆归档 ───────────────────────────────────────
    # Memory.md 条目达到此阈值时自动归档到 system_agents/memory/ 并重置
    master_memory_archive_threshold: int = 50

    # ── 暴力破解防护 ────────────────────────────────────────────
    max_failed_login_attempts: int = 5
    account_lockout_minutes: int = 15


@lru_cache
def get_settings() -> Settings:
    """单例模式获取配置，生产中通过环境变量注入"""
    return Settings()


settings = get_settings()

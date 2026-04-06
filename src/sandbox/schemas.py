"""
沙箱 I/O Schema
"""
from __future__ import annotations

from typing import Any, Optional
from pydantic import BaseModel, Field


class SkillInput(BaseModel):
    """技能执行输入"""
    skill_name: str = Field(description="技能名称")
    parameters: dict[str, Any] = Field(default_factory=dict, description="技能参数")
    user_id: str = Field(description="调用用户 ID（来自 JWT）")
    trace_id: str = Field(default="", description="追踪 ID")


class SkillOutput(BaseModel):
    """技能执行输出"""
    success: bool
    result: Any = None
    error: Optional[str] = None
    execution_time_ms: float = 0.0
    stdout: str = ""
    stderr: str = ""


class SandboxResult(BaseModel):
    """沙箱执行结果（包含元数据）"""
    skill_name: str
    success: bool
    result: Any = None
    error: Optional[str] = None
    execution_time_ms: float = 0.0
    memory_used_mb: float = 0.0
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""

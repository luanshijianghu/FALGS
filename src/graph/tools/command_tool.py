"""
命令执行 Tool — Agent 调用后在 Docker 沙箱中运行，执行完即销毁容器

所有需要执行命令行命令的 Agent 都通过此 Tool 路由到 DockerSandboxExecutor，
受全局信号量约束（最多 MAX_CONCURRENT_SANDBOXES=5 个沙箱并发，超出自动排队）。
"""
from __future__ import annotations

import json

import structlog
from langchain_core.tools import tool
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)


class CommandInput(BaseModel):
    command: str = Field(description="要执行的 shell 命令，在完全隔离的沙箱容器中运行")


def create_command_tool(user_id: str, trace_id: str):
    """
    工厂函数：创建绑定用户上下文的命令执行工具。

    安全保障：
    - 命令在 Docker 沙箱内运行（断网 / 只读文件系统 / nobody 用户）
    - 经过 ToolGuard 注入攻击过滤 + 8KB 输出截断
    - 沙箱容器执行完毕立即销毁
    """

    @tool("execute_command", args_schema=CommandInput)
    async def execute_command(command: str) -> str:
        """在沙箱容器中执行 shell 命令，执行完毕容器立即销毁"""
        from src.config import settings
        from src.sandbox.tool_guard import tool_guard

        # 纵深防御：双重检查（SEC-BACKDOOR:FIX）
        # sandbox_enabled=True（Docker 模式）时需显式开启 sandbox_allow_shell_command
        # sandbox_enabled=False（本机模式）时无需额外开关，直接放行
        if settings.sandbox_enabled and not settings.sandbox_allow_shell_command:
            logger.warning(
                "command_tool.disabled",
                user_id=user_id,
                trace_id=trace_id,
                hint="Docker 沙箱模式下需设置 SANDBOX_ALLOW_SHELL_COMMAND=true",
            )
            return "execute_command 已禁用：Docker 沙箱模式下需设置 SANDBOX_ALLOW_SHELL_COMMAND=true 才能执行命令"

        # ToolGuard：过滤参数注入攻击
        is_safe, reason = tool_guard.check_input(command)
        if not is_safe:
            return f"安全检查失败: {reason}"

        # 根据 sandbox_enabled 选择执行方式
        if settings.sandbox_enabled:
            # Docker 沙箱隔离执行
            wrapper_code = (
                "import json, subprocess, sys\n"
                "_proc = subprocess.run(\n"
                f"    {repr(command)},\n"
                "    capture_output=True,\n"
                "    text=True,\n"
                "    shell=True,\n"
                ")\n"
                'output = {"stdout": _proc.stdout, "stderr": _proc.stderr, '
                '"returncode": _proc.returncode}\n'
                "print(json.dumps(output, ensure_ascii=False))\n"
            )
            from src.sandbox.executor import get_executor
            result = await get_executor().execute(
                code=wrapper_code,
                parameters={},
                timeout_seconds=settings.sandbox_shell_timeout_seconds,
            )
        else:
            # 直接在本地执行（sandbox_enabled=False）
            from src.sandbox.local_executor import LocalExecutor
            logger.info(
                "command_tool.local_execution",
                user_id=user_id,
                trace_id=trace_id,
                hint="sandbox_enabled=False，命令在本地主机直接执行",
            )
            result = await LocalExecutor().execute_shell(
                command, timeout_seconds=settings.sandbox_shell_timeout_seconds
            )

        if not result.success:
            logger.warning(
                "command_tool.execution_failed",
                user_id=user_id,
                trace_id=trace_id,
                error=result.error,
            )
            return f"命令执行失败: {result.error}"

        # 解析输出（沙箱和本地均返回 result.result 为 dict）
        output = result.result
        if isinstance(output, dict):
            stdout = (output.get("stdout") or "").strip()
            stderr = (output.get("stderr") or "").strip()
            returncode = output.get("returncode", 0)

            if returncode != 0:
                detail = f"退出码 {returncode}"
                if stderr:
                    detail += f"\nstderr: {stderr}"
                if stdout:
                    detail += f"\nstdout: {stdout}"
                return tool_guard.truncate_output(detail)

            return tool_guard.truncate_output(stdout or "(命令无输出)")

        return tool_guard.truncate_output(str(output))

    return execute_command

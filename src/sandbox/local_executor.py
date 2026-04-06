"""
本地执行器 — 不使用 Docker，直接在当前主机上运行脚本/命令

适用场景：
1. sandbox_enabled=False 时的 execute_command（直接 shell 执行）
2. skills 有本地脚本文件时（版本控制的可信代码，无需容器隔离）

与 DockerSandboxExecutor 接口完全相同（execute() 方法签名一致），
可作为 DockerSandboxExecutor 的 drop-in 替代。

安全说明：
- 本地执行无容器级别的网络/文件系统隔离
- 仅适用于受信任的内部脚本（skills/ 目录中版本控制的代码）
- execute_command 的本地模式须在受信任环境下使用（sandbox_enabled=False 由运维主动配置）
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any

import structlog

from src.sandbox.schemas import SandboxResult

logger = structlog.get_logger(__name__)


class LocalExecutor:
    """
    本地脚本执行器。

    两种使用方式：
    A. execute(code, parameters, script_ext) — 执行完整脚本内容（skill 执行路径）
    B. execute_shell(command)                — 执行任意 shell 命令（execute_command 路径）
    """

    def __init__(self, default_timeout: int | None = None):
        from src.config import settings
        self._default_timeout = default_timeout or settings.sandbox_timeout_seconds

    async def execute(
        self,
        code: str,
        parameters: dict[str, Any],
        timeout_seconds: int | None = None,
        mem_limit_mb: int | None = None,   # 本地模式无法强制内存限制，接受参数但忽略
        script_ext: str = ".py",
    ) -> SandboxResult:
        """
        在本地进程中执行技能脚本（CLI 参数风格，与 DockerSandboxExecutor.execute 同签名）。

        执行流程：
        1. 将 code 写入临时文件
        2. 将 parameters 转换为 CLI 参数列表
        3. 用 subprocess 执行（asyncio.to_thread 避免阻塞事件循环）
        4. 解析 stdout JSON → SandboxResult
        """
        timeout = timeout_seconds or self._default_timeout
        start_time = time.monotonic()

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    self._run_local_script, code, parameters, script_ext
                ),
                timeout=timeout + 1,
            )
            result.execution_time_ms = (time.monotonic() - start_time) * 1000
            return result
        except asyncio.TimeoutError:
            elapsed_ms = (time.monotonic() - start_time) * 1000
            logger.warning("local_executor.timeout", elapsed_ms=elapsed_ms)
            return SandboxResult(
                skill_name="",
                success=False,
                error=f"本地执行超时（{timeout}s）",
                execution_time_ms=elapsed_ms,
                exit_code=124,
            )
        except Exception as e:
            logger.error("local_executor.execute_error", error=str(e))
            return SandboxResult(
                skill_name="",
                success=False,
                error=f"本地执行失败: {e}",
                execution_time_ms=(time.monotonic() - start_time) * 1000,
            )

    async def execute_shell(
        self,
        command: str,
        timeout_seconds: int | None = None,
    ) -> SandboxResult:
        """
        在本地 shell 中直接执行命令字符串（sandbox_enabled=False 时的 execute_command 路径）。
        """
        timeout = timeout_seconds or self._default_timeout
        start_time = time.monotonic()

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._run_shell_command, command),
                timeout=timeout + 1,
            )
            result.execution_time_ms = (time.monotonic() - start_time) * 1000
            return result
        except asyncio.TimeoutError:
            elapsed_ms = (time.monotonic() - start_time) * 1000
            return SandboxResult(
                skill_name="",
                success=False,
                error=f"命令执行超时（{timeout}s）",
                execution_time_ms=elapsed_ms,
                exit_code=124,
            )
        except Exception as e:
            return SandboxResult(
                skill_name="",
                success=False,
                error=f"命令执行失败: {e}",
                execution_time_ms=(time.monotonic() - start_time) * 1000,
            )

    # ── 同步实现（在 to_thread 中运行）─────────────────────────────────────────

    def _build_cli_args(self, parameters: dict[str, Any]) -> list[str]:
        """将参数字典转换为 CLI 参数列表（与沙箱内的 _to_args 逻辑完全一致）"""
        args: list[str] = []
        for k, v in parameters.items():
            if v is None:
                continue
            flag = "--" + str(k).replace("_", "-")
            if isinstance(v, bool):
                if v:
                    args.append(flag)
            elif isinstance(v, (list, tuple)):
                args.extend([flag, ",".join(str(x) for x in v)])
            else:
                args.extend([flag, str(v)])
        return args

    def _run_local_script(
        self,
        code: str,
        parameters: dict[str, Any],
        script_ext: str = ".py",
    ) -> SandboxResult:
        """将脚本写入临时文件，组装 CLI 参数，用 subprocess 直接运行"""
        suffix = script_ext if script_ext.startswith(".") else f".{script_ext}"
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=suffix,
            encoding="utf-8",
            delete=False,
        ) as f:
            f.write(code)
            tmp_path = f.name

        try:
            cli_args = self._build_cli_args(parameters)
            if suffix == ".py":
                runner = [sys.executable, tmp_path] + cli_args
            elif suffix == ".js":
                runner = ["node", tmp_path] + cli_args
            else:
                runner = ["sh", tmp_path] + cli_args

            proc = subprocess.run(
                runner,
                capture_output=True,
                text=True,
                timeout=None,   # 外层 asyncio.wait_for 控制超时
            )

            stdout = proc.stdout or ""
            stderr = proc.stderr or ""

            logger.debug(
                "local_executor.script_done",
                returncode=proc.returncode,
                stdout_len=len(stdout),
            )

            if proc.returncode != 0:
                return SandboxResult(
                    skill_name="",
                    success=False,
                    error=stderr or f"脚本退出码 {proc.returncode}",
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=proc.returncode,
                )

            # 解析 stdout JSON
            # 优先整体解析（处理 indent 格式化的多行 JSON，如 json.dumps(..., indent=2)）
            parsed_whole: Any = None
            try:
                parsed_whole = json.loads(stdout.strip())
            except json.JSONDecodeError:
                pass

            if parsed_whole is not None:
                if isinstance(parsed_whole, dict):
                    if parsed_whole.get("success") is False and "error" in parsed_whole:
                        return SandboxResult(
                            skill_name="", success=False,
                            error=parsed_whole["error"], stdout=stdout, exit_code=1,
                        )
                    if "success" in parsed_whole and "result" in parsed_whole:
                        return SandboxResult(
                            skill_name="", success=parsed_whole["success"],
                            result=parsed_whole.get("result"),
                            error=parsed_whole.get("error"), stdout=stdout, exit_code=0,
                        )
                return SandboxResult(
                    skill_name="", success=True,
                    result=parsed_whole, stdout=stdout, exit_code=0,
                )

            # 整体解析失败，逐行尝试（JSONL 格式兼容）
            for line in stdout.strip().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                    if not isinstance(parsed, dict):
                        # 非 dict（字符串/数字/布尔等）跳过，继续找下一行
                        continue
                    if parsed.get("success") is False and "error" in parsed:
                        return SandboxResult(
                            skill_name="", success=False,
                            error=parsed["error"], stdout=stdout, exit_code=1,
                        )
                    if "success" in parsed and "result" in parsed:
                        return SandboxResult(
                            skill_name="", success=parsed["success"],
                            result=parsed.get("result"),
                            error=parsed.get("error"), stdout=stdout, exit_code=0,
                        )
                    return SandboxResult(
                        skill_name="", success=True,
                        result=parsed, stdout=stdout, exit_code=0,
                    )
                except json.JSONDecodeError:
                    continue

            # stdout 无有效 JSON → 直接返回原始文本
            return SandboxResult(
                skill_name="", success=True,
                result=stdout.strip(), stdout=stdout, exit_code=0,
            )

        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _run_shell_command(self, command: str) -> SandboxResult:
        """直接执行 shell 命令字符串"""
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            shell=True,
            timeout=None,
        )
        output = {
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "returncode": proc.returncode,
        }
        return SandboxResult(
            skill_name="",
            success=proc.returncode == 0,
            result=output,
            error=(proc.stderr or "") if proc.returncode != 0 else None,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            exit_code=proc.returncode,
        )

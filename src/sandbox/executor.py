"""
Docker 沙箱执行器 — 断网 + tmpfs + nobody 用户 + 资源限制

并发控制：
- MAX_CONCURRENT_SANDBOXES = 5，超出自动进入 asyncio 队列等候（FIFO）
- 所有 DockerSandboxExecutor 实例共享同一个模块级信号量
- 每次 execute() 获得槽位后创建容器，执行完毕立即销毁，释放槽位

优化说明：
- docker / docker.errors 统一在 _run_container 顶部导入，避免 except 块遮掩原始异常
- _SCRIPT_RUNNER_TEMPLATE 支持 .py（python 解释器）和 .sh（sh 解释器）两种脚本类型
- Prometheus Gauge 指标（可选依赖，未安装时优雅降级）
- get_executor() 全局单例，避免每次调用重建对象
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import structlog

from src.config import settings
from src.sandbox.schemas import SandboxResult

logger = structlog.get_logger(__name__)

# ── 并发控制 ──────────────────────────────────────────────────────────────────
MAX_CONCURRENT_SANDBOXES = 5   # 最多同时运行的沙箱数量

# 延迟初始化：首次调用时绑定到当前事件循环
_sandbox_semaphore: asyncio.Semaphore | None = None
_sandbox_active: int = 0    # 当前占用槽位（正在运行）的沙箱数
_sandbox_queued: int = 0    # 当前排队等候获取槽位的请求数


def _get_semaphore() -> asyncio.Semaphore:
    global _sandbox_semaphore
    if _sandbox_semaphore is None:
        _sandbox_semaphore = asyncio.Semaphore(MAX_CONCURRENT_SANDBOXES)
    return _sandbox_semaphore


# ── Prometheus 指标（可选依赖，未安装时优雅降级）────────────────────────────
try:
    from prometheus_client import Gauge as _PGauge
    _prom_active    = _PGauge("sandbox_containers_active",  "当前正在运行的沙箱容器数")
    _prom_queued    = _PGauge("sandbox_containers_queued",  "正在排队等候沙箱槽位的请求数")
    _prom_available = _PGauge("sandbox_slots_available",    "可用沙箱槽位数")
except Exception:
    _prom_active = _prom_queued = _prom_available = None  # type: ignore


def _sync_metrics() -> None:
    """将内存计数器同步到 Prometheus Gauge（prometheus_client 未安装时为空操作）"""
    if _prom_active is None:
        return
    _prom_active.set(_sandbox_active)
    _prom_queued.set(_sandbox_queued)
    _prom_available.set(max(0, MAX_CONCURRENT_SANDBOXES - _sandbox_active))


# ── 全局单例 ─────────────────────────────────────────────────────────────────
_executor_singleton: "DockerSandboxExecutor | None" = None


def get_executor() -> "DockerSandboxExecutor":
    """返回全局共享的 DockerSandboxExecutor 单例（避免每次调用重建对象）"""
    global _executor_singleton
    if _executor_singleton is None:
        _executor_singleton = DockerSandboxExecutor()
    return _executor_singleton


# ── 沙箱脚本运行器模板（支持 .py / .sh / .js 三种脚本类型）───────────────
# script_repr : repr(脚本内容字符串)
# params_json : json.dumps(参数字典)
# ext_repr    : repr(".py") | repr(".sh") | repr(".js")
_SCRIPT_RUNNER_TEMPLATE = """\
import json, subprocess, sys

_SCRIPT = {script_repr}
_PARAMS = {params_json}
_EXT    = {ext_repr}
_FNAME  = '/tmp/_skill' + _EXT

with open(_FNAME, 'w', encoding='utf-8') as _f:
    _f.write(_SCRIPT)

def _to_args(p):
    a = []
    for k, v in p.items():
        if v is None:
            continue
        flag = '--' + str(k).replace('_', '-')
        if isinstance(v, bool):
            if v:
                a.append(flag)
        elif isinstance(v, (list, tuple)):
            a.extend([flag, ','.join(str(x) for x in v)])
        else:
            a.extend([flag, str(v)])
    return a

if _EXT == '.py':
    _runner = [sys.executable]
elif _EXT == '.js':
    _runner = ['node']
else:
    _runner = ['sh']

_proc = subprocess.run(
    _runner + [_FNAME] + _to_args(_PARAMS),
    capture_output=True,
    text=True,
)
if _proc.returncode == 0:
    sys.stdout.write(_proc.stdout)
else:
    sys.stdout.write(json.dumps({{"success": False, "error": _proc.stderr or "脚本执行失败"}}))
"""


class DockerSandboxExecutor:
    """
    Docker 沙箱执行器。

    安全约束（SEC-CMDi:FIX）：
    - network=none：完全断网，防止外联
    - tmpfs /tmp：内存文件系统，重启即清除
    - user=nobody：无写权限
    - mem_limit：内存上限 256MB
    - remove=True：执行后立即销毁容器
    - read_only=True：只读文件系统

    并发控制：
    - 全局信号量限制最多 MAX_CONCURRENT_SANDBOXES 个沙箱同时运行
    - 超出上限时请求自动排队（asyncio FIFO 队列），获得槽位后继续执行
    """

    def __init__(self):
        self._image = settings.sandbox_image
        self._default_timeout = settings.sandbox_timeout_seconds
        self._default_mem_mb = settings.sandbox_memory_mb

    @staticmethod
    def status() -> dict:
        """返回当前沙箱并发状态（用于监控/运维）"""
        return {
            "capacity": MAX_CONCURRENT_SANDBOXES,
            "active": _sandbox_active,
            "queued": _sandbox_queued,
            "available": max(0, MAX_CONCURRENT_SANDBOXES - _sandbox_active),
        }

    async def execute(
        self,
        code: str,
        parameters: dict[str, Any],
        timeout_seconds: int | None = None,
        mem_limit_mb: int | None = None,
        script_ext: str = ".py",
    ) -> SandboxResult:
        """
        在 Docker 沙箱中执行技能代码（CLI 参数风格）。

        script_ext: ".py" 使用 Python 解释器，".sh" 使用 sh 解释器。
        若当前 5 个槽位已满，自动排队等候；获得槽位后创建容器，
        执行完毕立即销毁容器并释放槽位。
        """
        global _sandbox_queued, _sandbox_active

        timeout = timeout_seconds or self._default_timeout
        mem_mb = mem_limit_mb or self._default_mem_mb

        # 生成运行器脚本
        params_json = json.dumps(parameters, ensure_ascii=False)
        entry_script = _SCRIPT_RUNNER_TEMPLATE.format(
            script_repr=repr(code),
            params_json=params_json,
            ext_repr=repr(script_ext),
        )

        semaphore = _get_semaphore()

        # asyncio 单线程：此处 check-then-act 无竞态
        need_queue = _sandbox_active >= MAX_CONCURRENT_SANDBOXES
        if need_queue:
            _sandbox_queued += 1
            _sync_metrics()
            logger.info(
                "sandbox.queued",
                active=_sandbox_active,
                queued=_sandbox_queued,
                capacity=MAX_CONCURRENT_SANDBOXES,
            )

        start_time = time.monotonic()

        try:
            async with semaphore:
                # ── 获得槽位 ──────────────────────────────────────────
                if need_queue:
                    _sandbox_queued = max(0, _sandbox_queued - 1)
                    wait_ms = (time.monotonic() - start_time) * 1000
                    logger.info(
                        "sandbox.slot_acquired",
                        wait_ms=round(wait_ms, 1),
                        queued_remaining=_sandbox_queued,
                    )

                _sandbox_active += 1
                _sync_metrics()
                logger.debug(
                    "sandbox.container_starting",
                    active=_sandbox_active,
                    queued=_sandbox_queued,
                    script_ext=script_ext,
                )

                try:
                    # 在线程池中同步运行容器，避免阻塞事件循环
                    result = await asyncio.wait_for(
                        asyncio.to_thread(self._run_container, entry_script, mem_mb),
                        timeout=timeout + 2,  # 额外 2s 缓冲
                    )
                    elapsed_ms = (time.monotonic() - start_time) * 1000
                    result.execution_time_ms = elapsed_ms
                    return result

                except asyncio.TimeoutError:
                    elapsed_ms = (time.monotonic() - start_time) * 1000
                    logger.warning("sandbox.timeout", elapsed_ms=elapsed_ms)
                    return SandboxResult(
                        skill_name="",
                        success=False,
                        error=f"技能执行超时（{timeout}s）",
                        execution_time_ms=elapsed_ms,
                        exit_code=124,
                    )
                except Exception as e:
                    logger.error("sandbox.execute_error", error=str(e))
                    return SandboxResult(
                        skill_name="",
                        success=False,
                        error=f"沙箱执行失败: {e}",
                        execution_time_ms=(time.monotonic() - start_time) * 1000,
                    )
                finally:
                    # 容器销毁（remove=True 已保证）后释放槽位
                    _sandbox_active = max(0, _sandbox_active - 1)
                    _sync_metrics()
                    logger.debug(
                        "sandbox.container_destroyed",
                        active=_sandbox_active,
                        queued=_sandbox_queued,
                    )

        except Exception as e:
            # semaphore.acquire() 本身失败（极罕见）
            if need_queue:
                _sandbox_queued = max(0, _sandbox_queued - 1)
                _sync_metrics()
            logger.error("sandbox.scheduler_error", error=str(e))
            return SandboxResult(
                skill_name="",
                success=False,
                error=f"沙箱调度失败: {e}",
            )

    def _run_container(self, entry_script: str, mem_mb: int) -> SandboxResult:
        """同步执行 Docker 容器（在线程池中运行，执行后立即销毁）"""
        # 统一在方法顶部导入，避免 except 块中 ImportError 遮掩原始异常
        import docker
        import docker.errors  # noqa: F401

        client = docker.from_env()

        try:
            container = client.containers.run(
                image=self._image,
                command=["python", "-c", entry_script],
                # ── 安全约束 ─────────────────────────────────────────
                network_mode="none",                        # 完全断网
                read_only=True,                             # 只读文件系统
                user="nobody",                              # 最低权限用户
                mem_limit=f"{mem_mb}m",                    # 内存限制
                nano_cpus=500_000_000,                     # 0.5 CPU
                tmpfs={"/tmp": "size=64m,noexec,nosuid"},  # 内存临时目录
                cap_drop=["ALL"],                          # 删除所有 capabilities
                security_opt=["no-new-privileges:true"],
                remove=True,                               # 执行完立即销毁
                detach=False,
                stdout=True,
                stderr=True,
            )

            stdout = container.decode("utf-8") if isinstance(container, bytes) else str(container)

            # ── 解析输出 JSON（兼容新旧两种格式）──────────────────────
            for line in stdout.strip().splitlines():
                try:
                    parsed = json.loads(line)
                    # 包装器错误标记：{"success": False, "error": "..."}
                    if parsed.get("success") is False and "error" in parsed:
                        return SandboxResult(
                            skill_name="",
                            success=False,
                            error=parsed["error"],
                            stdout=stdout,
                            exit_code=1,
                        )
                    # 旧格式：{"success": True, "result": {...}}
                    if "success" in parsed and "result" in parsed:
                        return SandboxResult(
                            skill_name="",
                            success=parsed["success"],
                            result=parsed.get("result"),
                            error=parsed.get("error"),
                            stdout=stdout,
                            exit_code=0,
                        )
                    # 新格式：脚本直接输出的 JSON（如 {"total": 42, "items": [...]}）
                    return SandboxResult(
                        skill_name="",
                        success=True,
                        result=parsed,
                        stdout=stdout,
                        exit_code=0,
                    )
                except json.JSONDecodeError:
                    continue

            return SandboxResult(
                skill_name="",
                success=False,
                error="技能未输出有效 JSON",
                stdout=stdout,
                exit_code=1,
            )

        except Exception as e:
            if isinstance(e, docker.errors.ContainerError):
                return SandboxResult(
                    skill_name="",
                    success=False,
                    error=f"容器异常退出，退出码: {e.exit_status}",
                    exit_code=e.exit_status,
                )
            return SandboxResult(
                skill_name="",
                success=False,
                error=str(e),
                exit_code=-1,
            )
        finally:
            try:
                client.close()
            except Exception:
                pass

"""
自适应并发信号量 — 基于滑动窗口错误率动态调整有效并发上限
并内置三态熔断器（CLOSED / OPEN / HALF_OPEN）+ 背压保护 + 分布式 Redis 状态同步

=== 并发调节策略（类 TCP 拥塞控制）===
- 错误率 > 50% → 并发降至 1（严重限流）
- 错误率 > 30% → 并发降至 ceil(max / 2)（温和限流）
- 错误率 ≤ 10% 且当前 < max → 缓慢恢复（每 20 次成功 +1）
- 其余         → 维持当前限制

=== 熔断器三态机 ===
          record(failure) 且错误率 > open_threshold
CLOSED ──────────────────────────────────────────→ OPEN
  ↑                                                  │ recovery_timeout 到期
  │ record(success) in HALF_OPEN                     ↓
  └──────────────────────────────────────────── HALF_OPEN
         record(failure) in HALF_OPEN → 退回 OPEN

- OPEN 状态：acquire() 立即抛出 CircuitBreakerError（快速失败，不占 slot）
- HALF_OPEN 状态：只允许 half_open_limit（默认 1）个探测并发
- CLOSED 状态：正常并发调节

=== 背压保护 ===
- max_queue_depth > 0 时，等待队列超过上限立即抛出 BackpressureError（快速失败）
- 防止极端负载下协程堆积导致内存爆炸

=== Prometheus 指标（可选，未安装时静默跳过）===
- a2a_sem_circuit_state{agent}  0=CLOSED 1=HALF_OPEN 2=OPEN
- a2a_sem_error_rate{agent}     滑动窗口错误率
- a2a_sem_in_use{agent}         当前占用 slot 数
- a2a_sem_limit{agent}          当前有效并发上限
- a2a_sem_waiting{agent}        当前等待队列深度

设计要点：
- asyncio.Semaphore 不支持动态修改 value，改用 asyncio.Condition 实现自制
  计数信号量，支持在持有锁时调整 _limit
- record() 在 acquire/release 之外调用（来自 a2a_coordinator 的成功/失败结果）
- 线程安全：全部操作在同一 event loop 内，asyncio.Condition 足够
"""
from __future__ import annotations

import asyncio
import enum
import math
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import structlog

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Prometheus 可选指标（未安装时静默跳过）
# ─────────────────────────────────────────────────────────────────────────────

try:
    from prometheus_client import Gauge as _PGauge

    _prom_circuit = _PGauge(
        "a2a_sem_circuit_state",
        "A2A semaphore circuit state (0=CLOSED 1=HALF_OPEN 2=OPEN)",
        ["agent"],
    )
    _prom_error_rate = _PGauge(
        "a2a_sem_error_rate",
        "A2A semaphore sliding window error rate",
        ["agent"],
    )
    _prom_in_use = _PGauge(
        "a2a_sem_in_use",
        "A2A semaphore slots currently in use",
        ["agent"],
    )
    _prom_limit = _PGauge(
        "a2a_sem_limit",
        "A2A semaphore current effective concurrency limit",
        ["agent"],
    )
    _prom_waiting = _PGauge(
        "a2a_sem_waiting",
        "A2A semaphore current wait queue depth",
        ["agent"],
    )
    _PROM_AVAILABLE = True
except ImportError:
    _PROM_AVAILABLE = False


# ─────────────────────────────────────────────────────────────────────────────
# 熔断器状态 & 异常 & 背压异常
# ─────────────────────────────────────────────────────────────────────────────

class CircuitState(enum.Enum):
    CLOSED    = "closed"       # 正常通行
    OPEN      = "open"         # 熔断，快速失败
    HALF_OPEN = "half_open"    # 探测恢复中


class CircuitBreakerError(RuntimeError):
    """熔断器 OPEN 时抛出，调用方应感知并不调用 record()。"""
    def __init__(self, limit: int, error_rate: float):
        super().__init__(
            f"Circuit OPEN — error_rate={error_rate:.0%}, limit={limit}; 请稍后重试"
        )
        self.limit = limit
        self.error_rate = error_rate


class BackpressureError(RuntimeError):
    """等待队列超过 max_queue_depth 时抛出，调用方应返回 429/503 + Retry-After。"""
    def __init__(self, waiting: int, max_depth: int):
        super().__init__(
            f"Backpressure — 等待队列 {waiting} 已达上限 {max_depth}，请稍后重试"
        )
        self.waiting = waiting
        self.max_depth = max_depth


# ─────────────────────────────────────────────────────────────────────────────
# AdaptiveSemaphore
# ─────────────────────────────────────────────────────────────────────────────

class AdaptiveSemaphore:
    """
    自适应并发信号量，内置三态熔断器 + 背压保护 + Prometheus 指标。

    用法：
        sem = AdaptiveSemaphore(initial=3, max_concurrency=5, name="alarm_agent")
        try:
            async with sem.acquire():
                await do_work()
            sem.record(success=True)
        except CircuitBreakerError:
            # 熔断开路，不调用 record()
            raise
        except BackpressureError:
            # 队列积压，返回 429/503
            raise
        except Exception:
            sem.record(success=False)
            raise
    """

    def __init__(
        self,
        initial: int,
        max_concurrency: int,
        name: str = "default",
        window_size: int = 20,
        open_threshold: float = 0.5,       # 错误率超此值触发熔断
        recovery_timeout: float = 30.0,    # OPEN → HALF_OPEN 的等待秒数
        half_open_limit: int = 1,          # HALF_OPEN 状态最大探测并发数
        max_queue_depth: int = 50,         # 等待队列深度上限（0=不限制）
    ):
        self._max = max_concurrency
        self._limit = initial
        self._current = 0                  # 当前持有许可数
        self._waiting = 0                  # 当前等待队列深度
        self._name = name
        self._lock = asyncio.Lock()
        self._cond = asyncio.Condition(self._lock)

        # 滑动窗口
        self._window: list[bool] = []
        self._window_size = window_size
        self._success_streak = 0
        self._cached_error_rate: float = 0.0  # record() 时更新，避免 _error_rate 重复遍历

        # 熔断器
        self._open_threshold = open_threshold
        self._recovery_timeout = recovery_timeout
        self._half_open_limit = half_open_limit
        self._circuit: CircuitState = CircuitState.CLOSED
        self._opened_at: float = 0.0

        # 背压
        self._max_queue_depth = max_queue_depth

        # Redis 熔断状态检查的本地缓存（避免每次 acquire 都查 Redis）
        self._redis_check_interval = 5.0   # 每 5 秒最多查一次 Redis
        self._last_redis_check_at: float = 0.0

    # ── 外部汇报结果 ─────────────────────────────────────────────────────────

    def record(self, success: bool) -> None:
        """
        汇报一次子 Agent 调用结果，触发并发上限 & 熔断器自适应调整。
        应在 acquire 块外部（任务完成后）调用。
        注意：CircuitBreakerError / BackpressureError 被捕获时不应调用此方法。
        """
        self._window.append(success)
        if len(self._window) > self._window_size:
            self._window.pop(0)

        # 更新缓存错误率（避免 _error_rate 属性每次遍历 window）
        self._cached_error_rate = (
            self._window.count(False) / len(self._window) if self._window else 0.0
        )

        if success:
            self._success_streak += 1
        else:
            self._success_streak = 0

        old_circuit = self._circuit
        self._update_circuit(success)

        if self._circuit in (CircuitState.CLOSED, CircuitState.HALF_OPEN):
            old_limit = self._limit
            self._limit = self._compute_limit()
            if self._limit != old_limit:
                logger.info(
                    "adaptive_sem.limit_changed",
                    agent=self._name,
                    old=old_limit,
                    new=self._limit,
                    error_rate=f"{self._error_rate:.0%}",
                    circuit=self._circuit.value,
                )

        if old_circuit != self._circuit:
            logger.info(
                "adaptive_sem.circuit_changed",
                agent=self._name,
                old=old_circuit.value,
                new=self._circuit.value,
                error_rate=f"{self._error_rate:.0%}",
            )

        self._update_metrics()
        asyncio.get_event_loop().call_soon(self._notify_all)

    def _update_circuit(self, success: bool) -> None:
        state = self._circuit
        if state == CircuitState.CLOSED:
            if self._error_rate > self._open_threshold:
                self._circuit = CircuitState.OPEN
                self._opened_at = time.monotonic()
                # 广播 OPEN 状态到 Redis，让其他实例快速感知
                self._async_push_circuit_open()
        elif state == CircuitState.HALF_OPEN:
            if success:
                self._circuit = CircuitState.CLOSED
                self._window.clear()
                self._success_streak = 0
                # 清除 Redis 中的 OPEN 标记，允许其他实例恢复
                self._async_clear_circuit_redis()
            else:
                self._circuit = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self._async_push_circuit_open()

    def _notify_all(self) -> None:
        async def _do():
            async with self._cond:
                self._cond.notify_all()
        asyncio.ensure_future(_do())

    # ── 分布式熔断状态同步（Redis）───────────────────────────────────────────
    # 多实例部署时，OPEN 状态通过 Redis 传播到其它实例：
    #   本实例触发 OPEN → 写 Redis（TTL=recovery_timeout*3）
    #   其它实例 acquire() 时检查 Redis，若 Redis=open 则本地也进入 OPEN
    # 只同步 OPEN（"告警"），恢复（CLOSED）由各实例自身的 record() 触发，不共享。

    def _redis_circuit_key(self) -> str:
        return f"sem:circuit:{self._name}"

    def _async_push_circuit_open(self) -> None:
        """fire-and-forget：向 Redis 广播 OPEN 状态，让其他实例快速感知"""
        async def _write():
            try:
                import redis.asyncio as aioredis
                from src.config import settings as _cfg
                ttl = int(self._recovery_timeout * 3)  # 比单次恢复窗口更长
                async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
                    await r.setex(self._redis_circuit_key(), ttl, "open")
            except Exception:
                pass  # 写失败不影响本地熔断逻辑
        asyncio.ensure_future(_write())

    def _async_clear_circuit_redis(self) -> None:
        """fire-and-forget：CLOSED 后清除 Redis 中的 OPEN 标记"""
        async def _del():
            try:
                import redis.asyncio as aioredis
                from src.config import settings as _cfg
                async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
                    await r.delete(self._redis_circuit_key())
            except Exception:
                pass
        asyncio.ensure_future(_del())

    async def _adopt_redis_circuit_if_open(self) -> bool:
        """
        检查 Redis 中是否有其他实例广播的 OPEN 状态。
        若有且本实例当前 CLOSED，则本地也进入 OPEN（同步熔断）。

        限流：每 _redis_check_interval 秒最多查一次 Redis，避免每次 acquire 都打 Redis。
        返回 True 表示本实例已进入 OPEN 状态（应快速失败）。
        """
        if self._circuit != CircuitState.CLOSED:
            return self._circuit == CircuitState.OPEN

        now = time.monotonic()
        if now - self._last_redis_check_at < self._redis_check_interval:
            return False   # 距上次检查不足 5s，跳过
        self._last_redis_check_at = now

        try:
            import redis.asyncio as aioredis
            from src.config import settings as _cfg
            async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
                val = await r.get(self._redis_circuit_key())
            if val == "open":
                self._circuit = CircuitState.OPEN
                self._opened_at = time.monotonic()
                logger.info(
                    "adaptive_sem.circuit_open_from_redis",
                    agent=self._name,
                    hint="其他实例已触发熔断，本实例同步采纳 OPEN 状态",
                )
                self._update_metrics()
                return True
        except Exception:
            pass
        return False

    # ── 信号量核心 ───────────────────────────────────────────────────────────

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        """
        获取一个并发许可。
        - OPEN 状态（本地 or Redis 广播）：立即抛出 CircuitBreakerError
        - 等待队列 ≥ max_queue_depth：立即抛出 BackpressureError
        - HALF_OPEN 状态：只允许 half_open_limit 个探测并发
        - CLOSED 状态：正常按 _limit 排队
        """
        self._maybe_transition_to_half_open()
        # 若本实例 CLOSED，检查 Redis 是否有其他实例广播的 OPEN 状态（分布式熔断同步）
        if self._circuit == CircuitState.CLOSED:
            await self._adopt_redis_circuit_if_open()
        if self._circuit == CircuitState.OPEN:
            raise CircuitBreakerError(self._limit, self._error_rate)

        effective_limit = (
            self._half_open_limit
            if self._circuit == CircuitState.HALF_OPEN
            else self._limit
        )

        async with self._cond:
            if self._current >= effective_limit:
                # 背压检查：等待队列超出上限时快速失败
                if self._max_queue_depth > 0 and self._waiting >= self._max_queue_depth:
                    raise BackpressureError(self._waiting, self._max_queue_depth)

                self._waiting += 1
                self._update_metrics()
                try:
                    while self._current >= effective_limit:
                        await self._cond.wait()
                        # wait 返回后重新检查熔断状态
                        self._maybe_transition_to_half_open()
                        if self._circuit == CircuitState.OPEN:
                            raise CircuitBreakerError(self._limit, self._error_rate)
                        effective_limit = (
                            self._half_open_limit
                            if self._circuit == CircuitState.HALF_OPEN
                            else self._limit
                        )
                finally:
                    self._waiting -= 1

            self._current += 1
            self._update_metrics()

        try:
            yield
        finally:
            async with self._cond:
                self._current -= 1
                self._update_metrics()
                self._cond.notify()

    def _maybe_transition_to_half_open(self) -> None:
        if (
            self._circuit == CircuitState.OPEN
            and time.monotonic() - self._opened_at >= self._recovery_timeout
        ):
            self._circuit = CircuitState.HALF_OPEN
            logger.info(
                "adaptive_sem.circuit_half_open",
                agent=self._name,
                recovery_timeout=self._recovery_timeout,
            )
            self._update_metrics()

    # ── Prometheus 指标更新 ──────────────────────────────────────────────────

    def _update_metrics(self) -> None:
        if not _PROM_AVAILABLE or not self._name:
            return
        _circuit_values = {
            CircuitState.CLOSED: 0,
            CircuitState.HALF_OPEN: 1,
            CircuitState.OPEN: 2,
        }
        lbl = {"agent": self._name}
        _prom_circuit.labels(**lbl).set(_circuit_values[self._circuit])
        _prom_error_rate.labels(**lbl).set(self._error_rate)
        _prom_in_use.labels(**lbl).set(self._current)
        _prom_limit.labels(**lbl).set(self._limit)
        _prom_waiting.labels(**lbl).set(self._waiting)

    # ── 内部计算 ─────────────────────────────────────────────────────────────

    @property
    def _error_rate(self) -> float:
        return self._cached_error_rate

    def _compute_limit(self) -> int:
        er = self._error_rate
        if er > 0.5:
            return 1
        if er > 0.3:
            return max(1, math.ceil(self._max / 2))
        if er <= 0.1 and self._success_streak >= 20 and self._limit < self._max:
            self._success_streak = 0
            return self._limit + 1
        return self._limit

    # ── 可观测性属性 ─────────────────────────────────────────────────────────

    @property
    def current_limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        return self._current

    @property
    def waiting(self) -> int:
        return self._waiting

    @property
    def error_rate(self) -> float:
        return self._error_rate

    @property
    def circuit_state(self) -> CircuitState:
        return self._circuit

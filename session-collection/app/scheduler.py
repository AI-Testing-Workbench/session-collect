"""定时调度：整点触发，但只在 agent 空闲期真正扫描。

两层策略：

1. **节奏**：每小时一次。``SCAN_ALIGN_TO_HOUR=true``（默认）时按 epoch 对齐到整点，
   即每小时第 0 分钟触发，而不是"服务启动时间 + 1 小时"；
2. **门控**：触发后先做空闲判定（无 busy/retry 会话 + 最近 ``SCAN_IDLE_QUIET_SECONDS``
   内无会话更新）。不满足则每 ``SCAN_IDLE_RETRY_SECONDS`` 复查一次，最多等
   ``SCAN_IDLE_MAX_WAIT_SECONDS``；超时则跳过本轮，等下个整点。

扫描窗口本身再由 ``SCAN_SAME_DAY_ONLY`` 钳到当天 00:00（见 Scanner）。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time

from .config import Settings
from .scanner import IdleState, ScanInProgressError, Scanner

logger = logging.getLogger(__name__)


class ScanScheduler:
    def __init__(self, settings: Settings, scanner: Scanner) -> None:
        self._settings = settings
        self._scanner = scanner
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._next_run_at: float | None = None
        self._last_run_at: float | None = None
        self._last_error: str | None = None
        self._last_skip_reason: str | None = None
        self._waiting_for_idle = False
        self._force_next = False

    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def next_run_at_ms(self) -> int | None:
        return int(self._next_run_at * 1000) if self._next_run_at else None

    @property
    def last_run_at_ms(self) -> int | None:
        return int(self._last_run_at * 1000) if self._last_run_at else None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def last_skip_reason(self) -> str | None:
        return self._last_skip_reason

    @property
    def waiting_for_idle(self) -> bool:
        return self._waiting_for_idle

    def info(self) -> dict[str, object]:
        idle = self._scanner.last_idle
        return {
            "running": self.running,
            "intervalSeconds": self._settings.scan_interval_seconds,
            "alignToHour": self._settings.scan_align_to_hour,
            "idleRequired": self._settings.scan_idle_required,
            "waitingForIdle": self._waiting_for_idle,
            "idleDeferrals": self._scanner.idle_deferrals,
            "lastIdle": idle.to_dict() if idle else None,
            "lastSkipReason": self._last_skip_reason,
            "nextRunAt": self.next_run_at_ms,
            "lastRunAt": self.last_run_at_ms,
            "lastError": self._last_error,
        }

    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="scan-scheduler")
        logger.info(
            "定时扫描已启动: 间隔 %ss, 对齐整点=%s, 启动即扫=%s, 只扫当天=%s, 空闲门控=%s",
            self._settings.scan_interval_seconds,
            self._settings.scan_align_to_hour,
            self._settings.scan_on_start,
            self._settings.scan_same_day_only,
            self._settings.scan_idle_required,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 退出阶段吞掉异常
                    pass
            self._task = None
        self._next_run_at = None

    def trigger_now(self, *, force: bool = False) -> None:
        """唤醒定时任务立即执行一轮（不影响后续整点节奏）。

        ``force=True`` 时跳过空闲门控（仅用于人工干预）。
        """

        self._force_next = force
        self._wake_event.set()

    # ------------------------------------------------------------------ #
    def _compute_next_run(self, now: float) -> float:
        interval = max(60, self._settings.scan_interval_seconds)
        if self._settings.scan_align_to_hour:
            return (math.floor(now / interval) + 1) * interval
        return now + interval

    async def _run_once(self, *, force: bool = False) -> None:
        # 空闲门控：不在 agent 跑任务时扫描，避免拉到半成品会话
        if self._settings.scan_idle_required and not force:
            self._waiting_for_idle = True
            try:
                idle: IdleState = await self._scanner.wait_for_idle(stop_event=self._stop_event)
            except Exception as exc:  # noqa: BLE001 - 门控失败不应打死调度
                self._last_error = f"空闲判定失败: {type(exc).__name__}: {exc}"
                logger.exception("空闲判定失败，跳过本轮: %s", exc)
                return
            finally:
                self._waiting_for_idle = False

            if not idle.idle:
                self._last_run_at = time.time()
                self._last_skip_reason = idle.reason
                logger.info("本轮定时扫描跳过：agent 未进入空闲期（%s）", idle.reason)
                return

        self._last_run_at = time.time()
        self._last_skip_reason = None
        try:
            await self._scanner.scan(trigger="schedule")
            self._last_error = None
        except ScanInProgressError:
            logger.info("上一轮扫描仍在进行，跳过本次定时触发")
        except Exception as exc:  # noqa: BLE001 - 定时任务必须自愈
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("定时扫描异常: %s", exc)

    async def _run_loop(self) -> None:
        if self._settings.scan_on_start:
            await self._run_once()

        while not self._stop_event.is_set():
            now = time.time()
            next_run = self._compute_next_run(now)
            self._next_run_at = next_run
            delay = max(0.0, next_run - now)

            stop_waiter = asyncio.create_task(self._stop_event.wait())
            wake_waiter = asyncio.create_task(self._wake_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {stop_waiter, wake_waiter},
                    timeout=delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                stop_waiter.cancel()
                wake_waiter.cancel()

            if self._stop_event.is_set():
                break

            self._next_run_at = None
            force = False
            if wake_waiter in done:
                self._wake_event.clear()
                force = self._force_next
                self._force_next = False
            await self._run_once(force=force)

        self._next_run_at = None
        logger.info("定时扫描已停止")

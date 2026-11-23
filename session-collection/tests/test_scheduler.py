"""定时调度测试（整点节奏 + 空闲门控）。"""

from __future__ import annotations

import asyncio

from app.config import Settings
from app.scanner import IdleState
from app.scheduler import ScanScheduler


class FakeScanner:
    def __init__(self, *, idle: bool = True, idle_sequence: list[bool] | None = None) -> None:
        self.calls = 0
        self.last_trigger: str | None = None
        self.last_idle: IdleState | None = None
        self.idle_deferrals = 0
        self.idle_checks = 0
        self._sequence = list(idle_sequence or [idle])

    async def wait_for_idle(self, *, max_wait_seconds=None, retry_seconds=None, stop_event=None) -> IdleState:
        self.idle_checks += 1
        allowed = self._sequence[min(self.idle_checks - 1, len(self._sequence) - 1)]
        state = IdleState(
            idle=allowed,
            reason="idle" if allowed else "2 个会话正在运行（busy/retry）",
            checked_at=0,
        )
        self.last_idle = state
        return state

    async def scan(self, *, trigger: str = "schedule") -> None:
        self.calls += 1
        self.last_trigger = trigger


def _settings(**overrides) -> Settings:
    settings = Settings(scan_interval_seconds=3600, scan_align_to_hour=True, scan_on_start=False)
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def test_aligned_next_run_snaps_to_hour():
    scheduler = ScanScheduler(_settings(), FakeScanner())
    assert scheduler._compute_next_run(3600.5) == 7200  # noqa: SLF001
    assert scheduler._compute_next_run(7199.9) == 7200  # noqa: SLF001


def test_unaligned_next_run_is_now_plus_interval():
    scheduler = ScanScheduler(_settings(scan_align_to_hour=False), FakeScanner())
    assert scheduler._compute_next_run(1000.0) == 1000.0 + 3600  # noqa: SLF001


def test_run_on_start_triggers_once_when_idle():
    scanner = FakeScanner()
    settings = _settings(scan_on_start=True)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.1)
        await scheduler.stop()

    asyncio.run(scenario())
    assert scanner.calls == 1
    assert scanner.last_trigger == "schedule"


def test_run_on_start_skips_when_agent_busy():
    scanner = FakeScanner(idle=False)
    settings = _settings(scan_on_start=True, scan_idle_required=True)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.1)
        info = scheduler.info()
        await scheduler.stop()
        return info

    info = asyncio.run(scenario())
    assert scanner.calls == 0
    assert info["waitingForIdle"] is False
    assert info["lastIdle"]["idle"] is False
    assert "busy" in (info["lastSkipReason"] or "")


def test_idle_gate_disabled_scans_even_if_busy():
    scanner = FakeScanner(idle=False)
    settings = _settings(scan_on_start=True, scan_idle_required=False)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.1)
        await scheduler.stop()

    asyncio.run(scenario())
    assert scanner.calls == 1
    assert scanner.idle_checks == 0


def test_trigger_now_wakes_scheduler():
    scanner = FakeScanner()
    settings = _settings(scan_on_start=False, scan_align_to_hour=False, scan_interval_seconds=3600)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.05)
        assert scanner.calls == 0
        scheduler.trigger_now()
        await asyncio.sleep(0.1)
        await scheduler.stop()

    asyncio.run(scenario())
    assert scanner.calls == 1


def test_trigger_now_force_bypasses_idle_gate():
    scanner = FakeScanner(idle=False)
    settings = _settings(scan_on_start=False, scan_align_to_hour=False, scan_interval_seconds=3600)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.05)
        scheduler.trigger_now(force=True)
        await asyncio.sleep(0.1)
        await scheduler.stop()

    asyncio.run(scenario())
    assert scanner.calls == 1
    assert scanner.idle_checks == 0


def test_info_reports_next_run_and_idle_fields():
    scheduler = ScanScheduler(_settings(), FakeScanner())
    info = scheduler.info()
    assert info["running"] is False
    assert info["intervalSeconds"] == 3600
    assert info["nextRunAt"] is None
    assert info["idleRequired"] is True
    assert info["waitingForIdle"] is False
    assert info["lastIdle"] is None


def test_scheduler_stops_during_idle_wait_without_scanning():
    scanner = FakeScanner(idle=False)
    settings = _settings(scan_on_start=True, scan_idle_required=True)

    async def scenario() -> None:
        scheduler = ScanScheduler(settings, scanner)
        scheduler.start()
        await asyncio.sleep(0.05)
        await scheduler.stop()

    asyncio.run(scenario())
    assert scanner.calls == 0

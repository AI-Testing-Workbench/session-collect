"""空闲门控与"只扫当天"窗口测试。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from app.config import Settings
from app.scanner import Scanner
from app.state import StateStore
from app.timeutil import local_day_start_ms


class StubClient:
    """只实现 check_idle 需要的两个方法。"""

    def __init__(self, *, status=None, sessions=None, status_ok: bool = True) -> None:
        self.status = status or {}
        self.sessions = sessions if sessions is not None else []
        self.status_ok = status_ok
        self.list_calls = 0

    async def session_status(self):
        return self.status, self.status_ok

    async def list_sessions(self, *, since_ms=None, limit=None):
        self.list_calls += 1
        return self.sessions[: (limit or len(self.sessions))]

    async def close(self) -> None:
        return None


def _settings(tmp_path, **overrides) -> Settings:
    settings = Settings(
        manager_enabled=False,
        agent_base_url="http://agent.test",
        agent_password="p",
        state_file=tmp_path / "state.json",
        report_callback_url="",
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _scanner(tmp_path, client: StubClient, **overrides) -> Scanner:
    settings = _settings(tmp_path, **overrides)
    return Scanner(settings, client=client, state=StateStore(settings.state_file))


def _session(updated: int) -> dict:
    return {"id": "ses_1", "time": {"created": updated - 1000, "updated": updated}}


def test_check_idle_false_when_session_busy(tmp_path):
    now = int(time.time() * 1000)
    client = StubClient(status={"ses_1": {"type": "busy"}})
    scanner = _scanner(tmp_path, client)

    state = asyncio.run(scanner.check_idle(now_ms=now))
    assert state.idle is False
    assert state.active_sessions == 1
    assert "运行" in state.reason
    assert client.list_calls == 0  # 有运行中会话就不必再看最近活动


def test_check_idle_false_when_recent_activity(tmp_path):
    now = int(time.time() * 1000)
    client = StubClient(sessions=[_session(now - 10_000)])
    scanner = _scanner(tmp_path, client, scan_idle_quiet_seconds=300)

    state = asyncio.run(scanner.check_idle(now_ms=now))
    assert state.idle is False
    assert state.last_activity_ms == now - 10_000
    assert "最近" in state.reason


def test_check_idle_true_when_quiet(tmp_path):
    now = int(time.time() * 1000)
    client = StubClient(sessions=[_session(now - 3_600_000)])
    scanner = _scanner(tmp_path, client, scan_idle_quiet_seconds=300)

    state = asyncio.run(scanner.check_idle(now_ms=now))
    assert state.idle is True
    assert "空闲" in state.reason
    assert scanner.last_idle is state


def test_check_idle_true_when_no_sessions_at_all(tmp_path):
    client = StubClient(sessions=[])
    scanner = _scanner(tmp_path, client)
    state = asyncio.run(scanner.check_idle())
    assert state.idle is True


def test_check_idle_false_when_status_unknown(tmp_path):
    client = StubClient(status_ok=False)
    scanner = _scanner(tmp_path, client)
    state = asyncio.run(scanner.check_idle())
    assert state.idle is False
    assert "无法获取" in state.reason


def test_check_idle_short_circuits_when_disabled(tmp_path):
    client = StubClient(status={"ses_1": {"type": "busy"}})
    scanner = _scanner(tmp_path, client, scan_idle_required=False)
    state = asyncio.run(scanner.check_idle())
    assert state.idle is True
    assert "关闭" in state.reason
    assert client.list_calls == 0


def test_wait_for_idle_returns_when_becoming_idle(tmp_path):
    now = int(time.time() * 1000)

    class FlakyClient(StubClient):
        def __init__(self) -> None:
            super().__init__()
            self.rounds = 0

        async def session_status(self):
            self.rounds += 1
            if self.rounds < 3:
                return {"ses_1": {"type": "busy"}}, True
            return {}, True

        async def list_sessions(self, *, since_ms=None, limit=None):
            return [_session(now - 3_600_000)]

    client = FlakyClient()
    scanner = _scanner(tmp_path, client, scan_idle_retry_seconds=1)

    state = asyncio.run(scanner.wait_for_idle(max_wait_seconds=10, retry_seconds=1))
    assert state.idle is True
    assert client.rounds == 3
    assert scanner.idle_deferrals == 2


def test_wait_for_idle_gives_up_after_max_wait(tmp_path):
    now = int(time.time() * 1000)
    client = StubClient(status={"ses_1": {"type": "busy"}})
    scanner = _scanner(tmp_path, client)

    started = time.time()
    state = asyncio.run(scanner.wait_for_idle(max_wait_seconds=1, retry_seconds=1))
    assert state.idle is False
    assert time.time() - started < 5
    assert scanner.idle_deferrals >= 1


def test_window_start_clamped_to_today(tmp_path):
    now = int(time.time() * 1000)
    scanner = _scanner(tmp_path, StubClient(), scan_same_day_only=True)
    day_start = local_day_start_ms(now)

    window = scanner._resolve_window_start(now - 3 * 24 * 3600 * 1000)  # noqa: SLF001
    assert window == day_start
    assert window > now - 24 * 3600 * 1000


def test_window_start_untouched_when_same_day_disabled(tmp_path):
    now = int(time.time() * 1000)
    since = now - 3 * 24 * 3600 * 1000
    scanner = _scanner(tmp_path, StubClient(), scan_same_day_only=False)
    assert scanner._resolve_window_start(since) == since  # noqa: SLF001


def test_window_start_uses_watermark_within_today(tmp_path):
    now = int(time.time() * 1000)
    scanner = _scanner(tmp_path, StubClient(), scan_same_day_only=True, scan_overlap_seconds=0)
    scanner.state.mark_scan(
        started_at=now - 60_000, finished_at=now - 30_000, window_start=None, processed_updated=now - 30_000
    )

    window = scanner._resolve_window_start(None)  # noqa: SLF001
    assert window == now - 30_000


def test_local_day_start_is_midnight_local():
    now = int(time.time() * 1000)
    start = local_day_start_ms(now)
    local = datetime.fromtimestamp(start / 1000)
    assert (local.hour, local.minute, local.second, local.microsecond) == (0, 0, 0, 0)
    assert start <= now

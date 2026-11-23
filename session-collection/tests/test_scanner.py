"""扫描编排端到端测试（MockTransport 模拟 agent 与回调服务）。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

from app.agent_client import AgentClient
from app.config import Settings
from app.reporter import CallbackReporter
from app.scanner import Scanner
from app.state import StateStore
from tests.fixtures import (
    assistant_message,
    make_archive,
    many_tool_parts,
    tool_part,
    user_message,
)


class FakeAgent:
    """最小化的 agent 行为：/session、/session/status、/session/{id}/export。"""

    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []
        self.archives: dict[str, dict[str, Any]] = {}
        self.status: dict[str, dict[str, Any]] = {}
        self.fail_export: set[str] = set()

    def info(self, session_id: str, *, updated: int) -> dict[str, Any]:
        return {
            "id": session_id,
            "slug": session_id,
            "projectID": "prj_test",
            "directory": "/workspace",
            "title": f"会话 {session_id}",
            "agent": "build",
            "version": "0.0.0",
            "time": {"created": updated - 10_000, "updated": updated},
        }

    def add(self, session_id: str, archive: dict[str, Any], *, updated: int) -> None:
        self.sessions.append(self.info(session_id, updated=updated))
        self.archives[session_id] = archive

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/session":
            since = request.url.params.get("start")
            sessions = list(self.sessions)
            if since:
                sessions = [item for item in sessions if item["time"]["updated"] >= int(since)]
            return httpx.Response(200, json=sessions)
        if path == "/session/status":
            return httpx.Response(200, json=self.status)
        if path.startswith("/session/") and path.endswith("/export"):
            session_id = path.split("/")[2]
            if session_id in self.fail_export:
                return httpx.Response(500, text="boom")
            archive = self.archives.get(session_id)
            if archive is None:
                return httpx.Response(404, json={"name": "NotFound"})
            return httpx.Response(200, json=archive)
        return httpx.Response(404, json={"name": "NotFound", "data": {"message": path}})


class FakeCallback:
    def __init__(self, *, status_code: int = 200) -> None:
        self.status_code = status_code
        self.payloads: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.payloads.append(json.loads(request.content))
        return httpx.Response(self.status_code, json={"ok": self.status_code < 400})


def build_scanner(tmp_path: Path, agent: FakeAgent, callback: FakeCallback) -> Scanner:
    settings = Settings(
        manager_enabled=False,
        sandbox_id="sbx-env-1",
        agent_base_url="http://agent.local",
        agent_list_limit=50,
        agent_concurrency=2,
        agent_retries=1,
        scan_lookback_hours=24,
        scan_overlap_seconds=0,
        report_callback_url="http://callback.local/report",
        report_callback_retries=1,
        report_callback_timeout_seconds=2,
        state_file=tmp_path / "state.json",
    )
    client = AgentClient(settings, transport=httpx.MockTransport(agent.handler))
    reporter = CallbackReporter(settings, transport=httpx.MockTransport(callback.handler))
    state = StateStore(settings.state_file)
    return Scanner(settings, client=client, state=state, reporter=reporter)


def test_scan_reports_sandbox_and_all_matched_session_ids(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()

    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(session_id="ses_ok", messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]),
        updated=now - 1_000,
    )
    agent.add(
        "ses_bad",
        make_archive(
            session_id="ses_bad",
            messages=[
                user_message(),
                assistant_message(parts=many_tool_parts(total=10, errors=1)),  # 10% 工具错误
            ],
        ),
        updated=now - 2_000,
    )
    agent.add(
        "ses_busy",
        make_archive(session_id="ses_busy", messages=[user_message(), assistant_message(completed=False)]),
        updated=now - 3_000,
    )
    agent.status = {"ses_busy": {"type": "busy"}}

    scanner = build_scanner(tmp_path, agent, callback)
    result = asyncio.run(scanner.scan(trigger="manual"))

    assert result.sessions_listed == 3
    assert result.sessions_skipped_busy == 1
    assert result.sessions_analyzed == 2
    assert {item.session_id for item in result.matched} == {"ses_ok", "ses_bad"}

    assert result.report is not None and result.report.ok
    assert len(callback.payloads) == 1
    payload = callback.payloads[0]
    assert payload["sandboxId"] == "sbx-env-1"
    assert set(payload["sessionIds"]) == {"ses_ok", "ses_bad"}
    assert payload["matchTypeCounts"] == {"completed": 1, "tool_error_rate": 1}

    bad = next(item for item in payload["sessions"] if item["sessionId"] == "ses_bad")
    assert bad["toolErrorRate"] == 0.1
    assert bad["sandboxId"] == "sbx-env-1"


def test_second_scan_does_not_re_report_unchanged_sessions(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(session_id="ses_ok", messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]),
        updated=now - 1_000,
    )

    scanner = build_scanner(tmp_path, agent, callback)
    first = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    second = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    assert len(first.reported) == 1
    assert len(second.reported) == 0
    assert second.report is None
    assert len(callback.payloads) == 1


def test_changed_session_signature_is_reported_again(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(session_id="ses_ok", messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]),
        updated=now - 1_000,
    )

    scanner = build_scanner(tmp_path, agent, callback)
    asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    # 会话内容变化（新增工具失败）后应再次上报
    agent.archives["ses_ok"] = make_archive(
        session_id="ses_ok",
        messages=[user_message(), assistant_message(parts=many_tool_parts(total=4, errors=1))],
        updated=now - 500,
    )
    agent.sessions[0]["time"]["updated"] = now - 500

    second = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    assert len(second.reported) == 1
    assert "tool_error_rate" in second.reported[0].match_types
    assert len(callback.payloads) == 2


def test_failed_callback_keeps_watermark_and_retries(tmp_path):
    agent = FakeAgent()
    failing = FakeCallback(status_code=500)
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(session_id="ses_ok", messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]),
        updated=now - 1_000,
    )

    scanner = build_scanner(tmp_path, agent, failing)
    first = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    assert first.report is not None and first.report.ok is False
    assert scanner.state.snapshot()["lastScanFinishedAt"] is None

    # 回调恢复后，下一轮应重新上报同一批会话（因为水位线没推进）
    failing.status_code = 200
    second = asyncio.run(scanner.scan(trigger="manual"))
    assert len(second.reported) == 1
    assert second.report is not None and second.report.ok


def test_dry_run_does_not_mark_reported(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(session_id="ses_ok", messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]),
        updated=now - 1_000,
    )

    scanner = build_scanner(tmp_path, agent, callback)
    result = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000, dry_run=True))

    assert result.report is not None and result.report.dry_run
    assert callback.payloads == []
    assert scanner.state.reported_count() == 1  # dry-run 也记录，避免反复命中


def test_concurrent_scan_is_rejected(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    scanner = build_scanner(tmp_path, agent, callback)

    async def scenario() -> None:
        async with scanner._scan_lock:  # noqa: SLF001 - 直接模拟"上一轮未结束"
            try:
                await scanner.scan(trigger="manual")
            except Exception as exc:  # noqa: BLE001
                assert type(exc).__name__ == "ScanInProgressError"
            else:  # pragma: no cover
                raise AssertionError("应当拒绝并发扫描")

    asyncio.run(scenario())

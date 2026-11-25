"""扫描编排端到端测试（MockTransport 模拟 agent 与 session-manager）。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

from app.agent_client import AgentClient
from app.config import Settings
from app.manager_client import ManagerClient
from app.scanner import Scanner
from app.state import StateStore
from tests.fixtures import (
    assistant_message,
    make_archive,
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
        if path in ("/session", "/experimental/session"):
            since = request.url.params.get("start")
            cursor = request.url.params.get("cursor")
            limit_raw = request.url.params.get("limit")
            limit = int(limit_raw) if limit_raw else None
            sessions = [item for item in self.sessions if item["time"]["updated"] >= int(since)] if since else list(self.sessions)
            sessions.sort(key=lambda item: item["time"]["updated"], reverse=True)
            if cursor:
                sessions = [item for item in sessions if item["time"]["updated"] < int(cursor)]
            next_cursor = None
            if limit is not None and len(sessions) > limit:
                sessions = sessions[:limit]
                next_cursor = str(sessions[-1]["time"]["updated"]) if sessions else None
            headers = {"x-next-cursor": next_cursor} if next_cursor else None
            return httpx.Response(200, json=sessions, headers=headers)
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


class FakeManagerServer:
    """最小的 session-manager：规则接口 + 可切换成败并记录请求的入库接口。"""

    def __init__(self) -> None:
        self.submit_status = 200
        self.rule_requests = 0
        self.submitted: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/rules":
            self.rule_requests += 1
            assert request.url.params.get("enabledOnly") == "true"
            return httpx.Response(
                200,
                json={
                    "count": 3,
                    "rules": [
                        {"id": 1, "name": "正常完成", "category": "state", "pattern": "completed", "enabled": True},
                        {
                            "id": 2,
                            "name": "python_traceback",
                            "category": "abnormal",
                            "pattern": r"Traceback \(most recent call last\)",
                            "enabled": True,
                        },
                        {
                            "id": 3,
                            "name": "tests_passed",
                            "category": "success",
                            "pattern": r"all tests passed",
                            "enabled": True,
                        },
                    ],
                },
            )
        if request.url.path == "/api/v1/collections":
            if self.submit_status >= 400:
                return httpx.Response(self.submit_status, json={"detail": "db down"})
            self.submitted.append(json.loads(request.content))
            count = len(self.submitted[-1].get("sessions") or [])
            return httpx.Response(200, json={"accepted": count, "affected": count})
        return httpx.Response(404, json={"detail": "not found"})


def build_scanner(
    tmp_path: Path, agent: FakeAgent, manager_server: FakeManagerServer | None = None
) -> tuple[Scanner, FakeManagerServer]:
    settings = Settings(
        manager_enabled=True,
        sandbox_id="sbx-env-1",
        agent_base_url="http://agent.local",
        agent_list_limit=50,
        agent_concurrency=2,
        agent_retries=1,
        scan_lookback_hours=24,
        scan_overlap_seconds=0,
        state_file=tmp_path / "state.json",
    )
    client = AgentClient(settings, transport=httpx.MockTransport(agent.handler))
    state = StateStore(settings.state_file)
    server = manager_server or FakeManagerServer()
    manager = ManagerClient(settings, transport=httpx.MockTransport(server.handler))
    return Scanner(settings, client=client, state=state, manager=manager), server


def test_scan_stores_all_matched_sessions(tmp_path):
    agent = FakeAgent()

    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(
            session_id="ses_ok",
            messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
        ),
        updated=now - 1_000,
    )
    agent.add(
        "ses_bad",
        make_archive(
            session_id="ses_bad",
            messages=[
                user_message(),
                assistant_message(parts=[tool_part(output="Traceback (most recent call last)")]),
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

    scanner, server = build_scanner(tmp_path, agent)
    result = asyncio.run(scanner.scan(trigger="manual"))

    assert result.sessions_listed == 3
    assert result.sessions_skipped_busy == 1
    assert result.sessions_analyzed == 2
    assert {item.session_id for item in result.matched} == {"ses_ok", "ses_bad"}

    assert result.storage is not None and result.storage.ok
    # manager 下发的 completed 状态规则让两条会话都命中 session_state，
    # 文本证据规则分别命中 success / abnormal
    assert len(server.submitted) == 1
    payload = server.submitted[0]
    assert payload["sandboxId"] == "sbx-env-1"
    assert set(payload["sessions"][i]["sessionId"] for i in range(2)) == {"ses_ok", "ses_bad"}
    assert payload["sessions"][0]["matchTypes"]

    bad = next(item for item in payload["sessions"] if item["sessionId"] == "ses_bad")
    assert bad["matchTypes"] == ["session_state", "abnormal"]
    assert bad["state"] == "completed"
    assert bad["abnormalHits"][0]["rule"] == "python_traceback"
    assert bad["sandboxId"] == "sbx-env-1"


def test_second_scan_does_not_resubmit_unchanged_sessions(tmp_path):
    agent = FakeAgent()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(
            session_id="ses_ok",
            messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
        ),
        updated=now - 1_000,
    )

    scanner, server = build_scanner(tmp_path, agent)
    first = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    second = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    assert len(first.submitted) == 1
    assert len(second.submitted) == 0
    assert second.storage is None
    assert len(server.submitted) == 1


def test_changed_session_signature_is_submitted_again(tmp_path):
    agent = FakeAgent()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(
            session_id="ses_ok",
            messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
        ),
        updated=now - 1_000,
    )

    scanner, server = build_scanner(tmp_path, agent)
    asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    # 规则命中集合变化（新增异常规则命中）后应再次入库
    agent.archives["ses_ok"] = make_archive(
        session_id="ses_ok",
        messages=[
            user_message(),
            assistant_message(parts=[tool_part(output="all tests passed\nTraceback (most recent call last)")]),
        ],
        updated=now - 500,
    )
    agent.sessions[0]["time"]["updated"] = now - 500

    second = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    assert len(second.submitted) == 1
    assert "abnormal" in second.submitted[0].match_types
    assert len(server.submitted) == 2


def test_failed_storage_keeps_watermark_and_retries(tmp_path):
    agent = FakeAgent()
    server = FakeManagerServer()
    server.submit_status = 503
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(
            session_id="ses_ok",
            messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
        ),
        updated=now - 1_000,
    )

    scanner, server = build_scanner(tmp_path, agent, server)
    first = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))
    assert first.storage is not None and first.storage.ok is False
    assert scanner.state.snapshot()["lastScanFinishedAt"] is None

    # 入库恢复后，下一轮应重新写入同一批会话（因为水位线没推进）
    server.submit_status = 200
    second = asyncio.run(scanner.scan(trigger="manual"))
    assert len(second.submitted) == 1
    assert second.storage is not None and second.storage.ok


def test_dry_run_does_not_mark_stored(tmp_path):
    agent = FakeAgent()
    now = int(time.time() * 1000)
    agent.add(
        "ses_ok",
        make_archive(
            session_id="ses_ok",
            messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
        ),
        updated=now - 1_000,
    )

    scanner, server = build_scanner(tmp_path, agent)
    result = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000, dry_run=True))

    assert result.storage is not None and result.storage.dry_run
    assert server.submitted == []
    assert scanner.state.stored_count() == 1  # dry-run 也记录，避免反复命中


def test_concurrent_scan_is_rejected(tmp_path):
    agent = FakeAgent()
    scanner, _ = build_scanner(tmp_path, agent)

    async def scenario() -> None:
        async with scanner._scan_lock:  # noqa: SLF001 - 直接模拟"上一轮未结束"
            try:
                await scanner.scan(trigger="manual")
            except Exception as exc:  # noqa: BLE001
                assert type(exc).__name__ == "ScanInProgressError"
            else:  # pragma: no cover
                raise AssertionError("应当拒绝并发扫描")

    asyncio.run(scenario())


def test_paged_list_covers_sessions_beyond_single_page(tmp_path):
    """窗口内会话超过单页 limit 时，分页应拉全，不再只取最新一页。"""
    agent = FakeAgent()
    now = int(time.time() * 1000)
    for i in range(7):
        agent.add(
            f"ses_{i}",
            make_archive(
                session_id=f"ses_{i}",
                updated=now - (i + 1) * 1_000,
                messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
            ),
            updated=now - (i + 1) * 1_000,
        )

    scanner, server = build_scanner(tmp_path, agent)
    scanner._settings.agent_list_limit = 3  # noqa: SLF001 - 单页 3 条，共 7 条
    result = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    assert result.sessions_listed == 7
    assert result.sessions_analyzed == 7
    assert len(result.matched) == 7
    assert result.storage is not None and result.storage.ok
    # 7 个 sessionId 全部入库（分页没有截断）
    stored_ids = {
        session["sessionId"]
        for payload in server.submitted
        for session in payload["sessions"]
    }
    assert stored_ids == {f"ses_{i}" for i in range(7)}


def test_store_in_batches_and_watermark_follows_oldest_processed(tmp_path):
    """按批入库：4 条命中、批大小 2 → 两批，逐批推进水位线到已处理的最大 updated。"""
    agent = FakeAgent()
    now = int(time.time() * 1000)
    for i in range(4):
        agent.add(
            f"ses_{i}",
            make_archive(
                session_id=f"ses_{i}",
                updated=now - (i + 1) * 1_000,
                messages=[user_message(), assistant_message(parts=[tool_part(output="all tests passed")])],
            ),
            updated=now - (i + 1) * 1_000,
        )

    scanner, server = build_scanner(tmp_path, agent)
    scanner._settings.store_batch_size = 2  # noqa: SLF001
    result = asyncio.run(scanner.scan(trigger="manual", since_ms=now - 3_600_000))

    assert result.batches == 2
    assert len(server.submitted) == 2
    assert all(len(payload["sessions"]) == 2 for payload in server.submitted)
    # 水位线锚点 = 4 条会话里 updated 最大的那条（now-1000）
    assert scanner.state.snapshot()["lastProcessedUpdated"] == now - 1_000

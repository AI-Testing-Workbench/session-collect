"""HTTP 接口测试（TestClient 会触发 lifespan，走真实扫描链路）。"""

from __future__ import annotations

import time

import httpx
from fastapi.testclient import TestClient

from app.api import create_app
from app.agent_client import AgentClient
from app.config import Settings
from app.manager_client import ManagerClient
from app.reporter import CallbackReporter
from app.scanner import Scanner
from app.state import StateStore
from tests.fixtures import assistant_message, make_archive, tool_part, user_message
from tests.test_scanner import FakeAgent, FakeCallback, _manager_rules_handler


def build_client(tmp_path, agent: FakeAgent, callback: FakeCallback, **overrides) -> TestClient:
    settings = Settings(
        manager_enabled=True,
        sandbox_id="sbx-api-1",
        agent_base_url="http://agent.local",
        agent_retries=1,
        scan_lookback_hours=24,
        report_callback_url="http://callback.local/report",
        report_callback_retries=1,
        report_callback_timeout_seconds=2,
        state_file=tmp_path / "state.json",
        **overrides,
    )
    scanner = Scanner(
        settings,
        client=AgentClient(settings, transport=httpx.MockTransport(agent.handler)),
        state=StateStore(settings.state_file),
        reporter=CallbackReporter(settings, transport=httpx.MockTransport(callback.handler)),
        manager=ManagerClient(settings, transport=httpx.MockTransport(_manager_rules_handler)),
    )
    app = create_app(settings, scanner=scanner, start_scheduler=False)
    return TestClient(app)


def test_idle_endpoint_reports_state(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = int(time.time() * 1000)
    agent.add("ses_recent", make_archive(session_id="ses_recent", messages=[user_message()]), updated=now - 5_000)

    with build_client(tmp_path, agent, callback) as client:
        body = client.get("/api/v1/idle").json()

    assert body["idle"]["idle"] is False
    assert body["idle"]["lastActivityAt"] == now - 5_000
    assert "deferrals" in body


def test_health_reports_idle_scheduler_fields(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    with build_client(tmp_path, agent, callback) as client:
        body = client.get("/health").json()

    assert body["scheduler"]["idleRequired"] is True
    assert body["scheduler"]["waitingForIdle"] is False
    assert "lastSkipReason" in body["scheduler"]


def test_scan_request_wait_for_idle_returns_409_when_busy(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = int(time.time() * 1000)
    agent.add("ses_busy", make_archive(session_id="ses_busy", messages=[user_message()]), updated=now - 1_000)
    agent.status = {"ses_busy": {"type": "busy"}}

    with build_client(
        tmp_path, agent, callback, scan_idle_max_wait_seconds=1, scan_idle_retry_seconds=1
    ) as client:
        response = client.post("/api/v1/scan", json={"waitForIdle": True, "sinceHours": 1})

    assert response.status_code == 409
    assert "空闲" in response.json()["detail"]


def _seed(agent: FakeAgent) -> int:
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
        "ses_err",
        make_archive(
            session_id="ses_err",
            messages=[
                user_message(),
                assistant_message(parts=[tool_part(output="Traceback (most recent call last):\nValueError: x")]),
            ],
        ),
        updated=now - 2_000,
    )
    return now


def test_health_and_scan_flow(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    now = _seed(agent)

    with build_client(tmp_path, agent, callback) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["sandboxId"] == "sbx-api-1"
        assert health["scheduler"]["running"] is False

        response = client.post("/api/v1/scan", json={"sinceHours": 1, "dryRun": False})
        assert response.status_code == 200
        body = response.json()
        assert body["sessionsListed"] == 2
        assert body["matchedCount"] == 2
        assert body["reportedCount"] == 2
        assert body["matchTypeCounts"] == {"session_state": 2, "abnormal": 1, "completed": 1}

        assert len(callback.payloads) == 1
        assert callback.payloads[0]["sandboxId"] == "sbx-api-1"
        assert set(callback.payloads[0]["sessionIds"]) == {"ses_ok", "ses_err"}

        state = client.get("/api/v1/state").json()
        assert state["reportedCount"] == 2
        assert state["lastScanFinishedAt"] is not None

        latest = client.get("/api/v1/scans/latest").json()
        assert latest["found"] is True
        assert latest["scan"]["scanId"] == body["scanId"]

        scans = client.get("/api/v1/scans").json()
        assert scans["count"] == 1

        effective = client.get("/api/v1/config").json()
        assert effective["sandboxId"] == "sbx-api-1"
        assert effective["rules"]["matchMode"] == "state_and_regex_and_metric_rules"

        # 第二轮不该重复上报
        second = client.post("/api/v1/scan", json={"sinceHours": 1}).json()
        assert second["matchedCount"] == 2
        assert second["reportedCount"] == 0


def test_sessions_completed_light_and_deep(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    _seed(agent)
    agent.status = {"ses_busy": {"type": "busy"}}
    agent.add(
        "ses_busy",
        make_archive(session_id="ses_busy", messages=[user_message(), assistant_message(completed=False)]),
        updated=int(time.time() * 1000),
    )

    with build_client(tmp_path, agent, callback) as client:
        light = client.get("/api/v1/sessions/completed", params={"sinceHours": 1}).json()
        assert light["analyzed"] is False
        assert light["skippedBusy"] == 1
        assert {item["sessionId"] for item in light["sessions"]} == {"ses_ok", "ses_err"}

        deep = client.get("/api/v1/sessions/completed", params={"sinceHours": 1, "analyze": True}).json()
        assert deep["analyzed"] is True
        # 深度判定只保留正常收尾的会话
        assert {item["sessionId"] for item in deep["sessions"]} == {"ses_ok", "ses_err"}
        assert all(item["state"] == "completed" for item in deep["sessions"])


def test_scan_bad_agent_returns_error_payload(tmp_path):
    class BrokenAgent(FakeAgent):
        def handler(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="down")

    with build_client(tmp_path, BrokenAgent(), FakeCallback()) as client:
        response = client.post("/api/v1/scan", json={"sinceHours": 1})
        assert response.status_code == 200
        assert response.json()["error"]
        assert response.json()["sessionsListed"] == 0

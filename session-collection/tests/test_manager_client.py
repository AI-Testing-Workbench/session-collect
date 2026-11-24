"""session-manager 客户端与扫描流程对接的测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.manager_client import ManagerClient
from app.scanner import Scanner

from tests.fixtures import assistant_message, make_archive, many_tool_parts, tool_part, user_message
from tests.test_scanner import FakeAgent, FakeCallback

NOW = int(time.time() * 1000)


class FakeManager:
    """模拟 session-manager 的 /api/v1/rules 和 /api/v1/collections。"""

    def __init__(
        self,
        *,
        rules: list[dict[str, Any]] | None = None,
        submit_status: int = 200,
    ) -> None:
        self.rules = rules if rules is not None else [
            {
                "id": 1,
                "name": "python_traceback",
                "category": "abnormal",
                "pattern": r"Traceback \(most recent call last\)",
                "severity": "error",
                "description": "Python 堆栈",
                "enabled": True,
            },
            {
                "id": 2,
                "name": "custom_bad_word",
                "category": "abnormal",
                "pattern": r"\bBADWORD\b",
                "severity": "error",
                "description": "自定义异常关键词",
                "enabled": True,
            },
            {
                "id": 3,
                "name": "broken_regex",
                "category": "abnormal",
                "pattern": r"([unclosed",
                "severity": "error",
                "enabled": True,
            },
            # session-manager 首次启动写入的三条默认规则之一（threshold 类别）
            {
                "id": 4,
                "name": "工具错误率≥5%",
                "category": "threshold",
                "pattern": "tool_error_rate>=0.05",
                "severity": "error",
                "description": "默认规则：工具调用错误率 ≥ 5%",
                "enabled": True,
            },
        ]
        self.submit_status = submit_status
        self.rule_requests = 0
        self.submitted: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/rules":
            self.rule_requests += 1
            assert request.url.params.get("enabledOnly") == "true"
            return httpx.Response(200, json={"count": len(self.rules), "rules": self.rules})
        if request.url.path == "/api/v1/collections":
            if self.submit_status >= 400:
                return httpx.Response(self.submit_status, json={"detail": "db down"})
            self.submitted.append(json.loads(request.content))
            count = len(self.submitted[-1].get("sessions") or [])
            return httpx.Response(200, json={"accepted": count, "affected": count})
        return httpx.Response(404, json={"detail": "not found"})


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        sandbox_id="sbx-cloud-001",
        agent_base_url="http://agent.local",
        agent_list_limit=50,
        agent_concurrency=2,
        agent_retries=1,
        report_callback_url="http://callback.local/report",
        report_callback_retries=1,
        report_callback_timeout_seconds=2,
        manager_base_url="http://manager.local",
        manager_retries=1,
        manager_timeout_seconds=2,
        state_file=tmp_path / "state.json",
    )


def test_fetch_enabled_rules_converts_and_skips_invalid():
    manager = FakeManager()

    async def scenario():
        async with ManagerClient(_settings(Path("/tmp")), transport=httpx.MockTransport(manager.handler)) as client:
            return await client.fetch_enabled_rules()

    fetched = asyncio.run(scenario())
    names = [r.name for r in fetched.abnormal]
    assert "python_traceback" in names and "custom_bad_word" in names
    # 非法正则被跳过
    assert "broken_regex" not in names
    # threshold 规则解析为数据规则，与正则规则分开存放
    assert len(fetched.pattern_rules) == 2
    assert [r.name for r in fetched.metrics] == ["工具错误率≥5%"]
    assert fetched.metrics[0].metric == "tool_error_rate"
    assert fetched.metrics[0].value == 0.05
    assert fetched.total_count == 3
    assert manager.rule_requests == 1


def test_fetch_enabled_rules_parses_threshold_metrics():
    manager = FakeManager(rules=[
        {"id": 1, "name": "bad_fmt", "category": "threshold", "pattern": "rate>0.5", "enabled": True},
        {"id": 2, "name": "bad_range", "category": "threshold", "pattern": "tool_error_rate>=1.5", "enabled": True},
        {"id": 3, "name": "good", "category": "threshold", "pattern": "tool_error_rate>=0.1", "enabled": True},
        {"id": 4, "name": "err_count", "category": "threshold", "pattern": "error_count >= 2", "enabled": True},
    ])

    async def scenario():
        async with ManagerClient(_settings(Path("/tmp")), transport=httpx.MockTransport(manager.handler)) as client:
            return await client.fetch_enabled_rules()

    fetched = asyncio.run(scenario())
    # 非法格式/越界指标被跳过，合法的两条解析成数据规则
    assert not fetched.pattern_rules
    assert [r.name for r in fetched.metrics] == ["good", "err_count"]
    assert fetched.metrics[0].value == 0.1
    assert fetched.metrics[1].metric == "error_count"
    assert fetched.metrics[1].op == ">="


def test_submit_sessions_payload_shape():
    manager = FakeManager()
    from app.models import SessionAnalysis

    analysis = SessionAnalysis(session_id="ses_1", sandbox_id="sbx-cloud-001", state="completed")

    async def scenario():
        async with ManagerClient(_settings(Path("/tmp")), transport=httpx.MockTransport(manager.handler)) as client:
            return await client.submit_sessions([analysis], scan_id="scn_x", sandbox_id="sbx-cloud-001")

    result = asyncio.run(scenario())

    assert result.ok
    body = manager.submitted[0]
    assert body["scanId"] == "scn_x"
    assert body["sandboxId"] == "sbx-cloud-001"
    assert body["sessions"][0]["sessionId"] == "ses_1"
    assert "collectedAt" in body


def test_scanner_uses_manager_rules_and_stores_results(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    manager = FakeManager()    # 只有内置规则能命中的输出改成 BADWORD：只有 manager 里的 custom_bad_word 能发现
    agent.add(
        "ses_mgr",
        make_archive(
            session_id="ses_mgr",
            messages=[user_message(), assistant_message(parts=[tool_part(output="everything BADWORD ok")])],
        ),
        updated=NOW - 1_000,
    )

    settings = _settings(tmp_path)
    scanner = Scanner(
        settings,
        client=httpx_ready_agent(settings, agent),
        state=None,
        reporter=httpx_ready_reporter(settings, callback),
        manager=httpx_ready_manager(settings, manager),
    )

    async def scenario():
        await scanner.start()
        try:
            return await scanner.scan(trigger="manual", since_ms=NOW - 3_600_000)
        finally:
            await scanner.stop()

    result = asyncio.run(scenario())

    # manager 下发 2 条合法正则 + 1 条数据规则；非法正则被忽略
    assert result.rules_count == 3
    assert len(result.matched) == 1
    assert [h.rule for h in result.matched[0].abnormal_hits] == ["custom_bad_word"]
    assert result.storage is not None and result.storage.ok
    assert len(result.reported) == 1
    assert manager.submitted and manager.submitted[0]["sessions"][0]["sessionId"] == "ses_mgr"
    # 上报成功 → 水位线推进，第二轮不再上报
    second = asyncio.run(scenario())
    assert len(second.reported) == 0


def test_scanner_threshold_rule_collects_and_stores(tmp_path):
    """threshold 数据规则命中时，会话会被采集并入库。"""

    agent = FakeAgent()
    callback = FakeCallback()
    manager = FakeManager()

    agent.add(
        "ses_rate",
        make_archive(
            session_id="ses_rate",
            messages=[
                user_message(),
                assistant_message(parts=many_tool_parts(total=10, errors=2)),
            ],
        ),
        updated=NOW - 1_000,
    )

    settings = _settings(tmp_path)
    scanner = Scanner(
        settings,
        client=httpx_ready_agent(settings, agent),
        state=None,
        reporter=httpx_ready_reporter(settings, callback),
        manager=httpx_ready_manager(settings, manager),
    )

    async def scenario():
        await scanner.start()
        try:
            return await scanner.scan(trigger="manual", since_ms=NOW - 3_600_000)
        finally:
            await scanner.stop()

    result = asyncio.run(scenario())
    assert result.rules_count == 3
    assert len(result.matched) == 1
    assert result.matched[0].match_types == ["tool_error_rate"]
    assert [hit.rule for hit in result.matched[0].metric_hits] == ["工具错误率≥5%"]
    assert result.report is not None and result.report.ok
    assert result.storage is not None and result.storage.ok
    assert manager.submitted and manager.submitted[0]["sessions"][0]["sessionId"] == "ses_rate"


def test_scanner_skips_submit_when_sandbox_id_missing(tmp_path):
    """sandboxId 为空时不再发注定 400 的请求，而是本地给出可诊断错误。"""

    agent = FakeAgent()
    callback = FakeCallback()
    manager = FakeManager()

    agent.add(
        "ses_nosbx",
        make_archive(
            session_id="ses_nosbx",
            messages=[user_message(), assistant_message(parts=[tool_part(output="Traceback (most recent call last)")])],
        ),
        updated=NOW - 1_000,
    )

    settings = _settings(tmp_path)
    settings.sandbox_id = ""
    settings.agent_auth_process_lookup = False  # 测试环境不做进程探测
    scanner = Scanner(
        settings,
        client=httpx_ready_agent(settings, agent),
        state=None,
        reporter=httpx_ready_reporter(settings, callback),
        manager=httpx_ready_manager(settings, manager),
    )

    async def scenario():
        await scanner.start()
        try:
            return await scanner.scan(trigger="manual", since_ms=NOW - 3_600_000)
        finally:
            await scanner.stop()

    result = asyncio.run(scenario())

    assert len(result.matched) == 1
    assert result.storage is not None and not result.storage.ok
    assert "TESTAGENT_CLOUD_SERVICE_ID" in (result.storage.error or "")
    # 没有向 manager 发送任何入库请求
    assert manager.submitted == []
    # 入库失败同样阻塞水位线
    second = asyncio.run(scenario())
    assert len(second.reported) == 1


def test_storage_failure_blocks_watermark(tmp_path):
    agent = FakeAgent()
    callback = FakeCallback()
    manager = FakeManager(submit_status=503)

    agent.add(
        "ses_store",
        make_archive(
            session_id="ses_store",
            messages=[user_message(), assistant_message(parts=[tool_part(output="Traceback (most recent call last)")])],
        ),
        updated=NOW - 1_000,
    )

    settings = _settings(tmp_path)
    scanner = Scanner(
        settings,
        client=httpx_ready_agent(settings, agent),
        reporter=httpx_ready_reporter(settings, callback),
        manager=httpx_ready_manager(settings, manager),
    )

    async def scenario():
        await scanner.start()
        try:
            return await scanner.scan(trigger="manual", since_ms=NOW - 3_600_000)
        finally:
            await scanner.stop()

    result = asyncio.run(scenario())

    assert result.report is not None and result.report.ok
    assert result.storage is not None and not result.storage.ok
    # 写入失败 → 水位线不推进，下一轮重新覆盖同一窗口并再次上报
    second = asyncio.run(scenario())
    assert len(second.reported) == 1


def httpx_ready_agent(settings: Settings, agent: FakeAgent):
    from app.agent_client import AgentClient

    return AgentClient(settings, transport=httpx.MockTransport(agent.handler))


def httpx_ready_reporter(settings: Settings, callback: FakeCallback):
    from app.reporter import CallbackReporter

    return CallbackReporter(settings, transport=httpx.MockTransport(callback.handler))


def httpx_ready_manager(settings: Settings, manager: FakeManager):
    return ManagerClient(settings, transport=httpx.MockTransport(manager.handler))

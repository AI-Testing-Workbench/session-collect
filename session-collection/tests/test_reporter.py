"""回调上报测试。"""

from __future__ import annotations

import asyncio
import json

import httpx

from app.config import Settings
from app.models import SessionAnalysis
from app.reporter import CallbackReporter, build_payload


def _settings(**overrides) -> Settings:
    base = Settings(
        sandbox_id="sbx-123",
        report_callback_url="http://callback.local/report",
        report_callback_token="tok",
        report_callback_retries=1,
        report_callback_timeout_seconds=2,
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _analysis(session_id: str = "ses_1") -> SessionAnalysis:
    return SessionAnalysis(
        session_id=session_id,
        sandbox_id="sbx-123",
        status="failed",
        match_types=["abnormal", "tool_error_rate"],
        tool_calls=10,
        tool_errors=2,
        tool_error_rate=0.2,
    )


def test_build_payload_contains_sandbox_and_all_session_ids():
    payload = build_payload(
        settings=_settings(),
        sessions=[_analysis("ses_1"), _analysis("ses_2")],
        scan_at=1_700_000_000_000,
        scan_id="scan-1",
    )

    assert payload["sandboxId"] == "sbx-123"
    assert payload["sessionIds"] == ["ses_1", "ses_2"]
    assert payload["count"] == 2
    assert payload["matchTypeCounts"] == {"abnormal": 2, "tool_error_rate": 2}
    assert payload["sessions"][0]["sandboxId"] == "sbx-123"


def test_dry_run_when_url_missing():
    settings = _settings(report_callback_url="")
    reporter = CallbackReporter(settings)
    result = asyncio.run(reporter.send({"sessionIds": []}))
    assert result.ok and result.skipped and result.dry_run


def test_post_success_sends_bearer_token():
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    reporter = CallbackReporter(_settings(), transport=httpx.MockTransport(handler))
    result = asyncio.run(reporter.send({"sandboxId": "sbx-123", "sessionIds": ["ses_1"]}))

    assert result.ok and result.status_code == 200
    assert captured["url"] == "http://callback.local/report"
    assert captured["auth"] == "Bearer tok"
    assert captured["body"]["sessionIds"] == ["ses_1"]


def test_retry_then_success():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, text="ok")

    reporter = CallbackReporter(_settings(report_callback_retries=3), transport=httpx.MockTransport(handler))
    result = asyncio.run(reporter.send({"sessionIds": ["ses_1"]}))

    assert result.ok is True
    assert result.attempts == 2
    assert calls["n"] == 2


def test_client_error_is_not_retried():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    reporter = CallbackReporter(_settings(report_callback_retries=3), transport=httpx.MockTransport(handler))
    result = asyncio.run(reporter.send({"sessionIds": ["ses_1"]}))

    assert result.ok is False
    assert result.status_code == 400
    assert calls["n"] == 1

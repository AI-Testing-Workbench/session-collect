"""agent 客户端鉴权测试：密码 / 静态令牌 / bootstrap 自举 / 401 刷新。"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from app.agent_client import AgentApiError, AgentClient
from app.config import Settings


def _token(username: str, password: str) -> str:
    """bootstrap 接口返回的 token：base64(user:pass)，不含 "Basic " 前缀。"""

    raw = f"{username}:{password}".encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _basic(username: str, password: str) -> str:
    return "Basic " + _token(username, password)


class FakeAgent:
    """最小 agent：/testagent/server/auth + /session，可要求 Basic 鉴权。"""

    def __init__(
        self,
        *,
        password: str = "s3cret",
        tokens: list[str | None] | None = None,
        auth_status: int = 200,
    ) -> None:
        self.password = password
        if tokens is not None:
            self.tokens = tokens
        else:
            # 服务端未设密码时 bootstrap 返回 token=null
            self.tokens = [_token("opencode", password)] if password else [None]
        self.auth_status = auth_status
        self.requests: list[httpx.Request] = []
        self.auth_calls = 0

    def _authorized(self, request: httpx.Request) -> bool:
        if not self.password:
            return True
        return request.headers.get("Authorization") == _basic("opencode", self.password)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if path == "/testagent/server/auth":
            self.auth_calls += 1
            if self.auth_status >= 400:
                return httpx.Response(self.auth_status, json={"name": "Boom"})
            index = min(self.auth_calls - 1, len(self.tokens) - 1)
            return httpx.Response(200, json={"username": "opencode", "token": self.tokens[index]})

        if not self._authorized(request):
            return httpx.Response(
                401,
                json={"name": "Unauthorized"},
                headers={"www-authenticate": 'Basic realm="Secure Area"'},
            )

        if path == "/session":
            return httpx.Response(200, json=[{"id": "ses_a", "title": "t"}])
        if path == "/session/status":
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"name": "NotFound"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "agent_base_url": "http://agent.test",
        "agent_retries": 1,
        "agent_timeout_seconds": 5.0,
    }
    base.update(overrides)
    return Settings(**base)


def test_bootstrap_fetches_token_then_calls_session():
    async def scenario() -> None:
        agent = FakeAgent()
        async with AgentClient(_settings(), transport=agent.transport()) as client:
            sessions = await client.list_sessions()

        assert [item["id"] for item in sessions] == ["ses_a"]
        assert agent.paths[:2] == ["/testagent/server/auth", "/session"]
        # 自举请求本身不带凭据，业务请求才带
        assert "Authorization" not in agent.requests[0].headers
        assert agent.requests[1].headers["Authorization"] == _basic("opencode", "s3cret")
        assert agent.auth_calls == 1

    asyncio.run(scenario())


def test_bootstrap_result_is_cached_between_calls():
    async def scenario() -> None:
        agent = FakeAgent()
        async with AgentClient(_settings(), transport=agent.transport()) as client:
            await client.list_sessions()
            await client.list_sessions()

        assert agent.auth_calls == 1
        assert agent.paths.count("/session") == 2

    asyncio.run(scenario())


def test_static_token_skips_bootstrap():
    async def scenario() -> None:
        agent = FakeAgent()
        settings = _settings(agent_auth_token=_token("opencode", "s3cret"))
        async with AgentClient(settings, transport=agent.transport()) as client:
            assert await client.probe() is True

        assert "/testagent/server/auth" not in agent.paths
        assert agent.requests[0].headers["Authorization"] == _basic("opencode", "s3cret")

    asyncio.run(scenario())


def test_password_takes_priority_over_token_and_bootstrap():
    async def scenario() -> None:
        agent = FakeAgent()
        settings = _settings(agent_password="s3cret", agent_auth_token="stale-token")
        async with AgentClient(settings, transport=agent.transport()) as client:
            assert await client.probe() is True

        assert "/testagent/server/auth" not in agent.paths
        assert agent.requests[0].headers["Authorization"] == _basic("opencode", "s3cret")

    asyncio.run(scenario())


def test_null_token_means_no_auth_header():
    async def scenario() -> None:
        agent = FakeAgent(password="")
        async with AgentClient(_settings(), transport=agent.transport()) as client:
            sessions = await client.list_sessions()

        assert sessions
        assert "Authorization" not in agent.requests[-1].headers

    asyncio.run(scenario())


def test_401_refreshes_token_and_retries():
    async def scenario() -> None:
        stale = _token("opencode", "old")
        fresh = _token("opencode", "s3cret")
        agent = FakeAgent(tokens=[stale, fresh])

        async with AgentClient(_settings(), transport=agent.transport()) as client:
            sessions = await client.list_sessions()

        assert sessions
        assert agent.auth_calls == 2
        assert agent.paths[:3] == ["/testagent/server/auth", "/session", "/testagent/server/auth"]

    asyncio.run(scenario())


def test_401_without_bootstrap_raises_with_hint():
    async def scenario() -> None:
        agent = FakeAgent()
        settings = _settings(agent_auth_bootstrap=False)
        async with AgentClient(settings, transport=agent.transport()) as client:
            with pytest.raises(AgentApiError) as excinfo:
                await client.list_sessions()

        assert excinfo.value.status_code == 401
        assert "AGENT_PASSWORD" in str(excinfo.value)

    asyncio.run(scenario())


def test_export_html_falls_back_to_get_and_message():
    """旧版核心的 /export 会兜底返回 Web UI HTML，需回退 get+message。"""

    async def scenario() -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            calls.append(path)
            if path.endswith("/export"):
                return httpx.Response(200, text="<!doctype html><html></html>", headers={"content-type": "text/html"})
            if path.endswith("/message"):
                return httpx.Response(200, json=[{"info": {}, "parts": []}])
            if path.count("/") == 2:
                return httpx.Response(200, json={"id": "ses_x", "title": "t"})
            return httpx.Response(404, json={})

        settings = _settings(agent_password="p")
        async with AgentClient(settings, transport=httpx.MockTransport(handler)) as client:
            archive = await client.export_session("ses_x")

        assert archive["info"]["id"] == "ses_x"
        assert archive["messages"] == [{"info": {}, "parts": []}]
        assert "/session/ses_x/export" in calls and "/session/ses_x/message" in calls

    asyncio.run(scenario())


def test_bootstrap_401_falls_back_to_process_env(monkeypatch):
    async def scenario() -> None:
        agent = FakeAgent(auth_status=401)
        monkeypatch.setattr(
            "app.agent_client.find_server_credentials",
            lambda base_url: "Basic " + _token("opencode", "s3cret"),
        )
        async with AgentClient(_settings(), transport=agent.transport()) as client:
            sessions = await client.list_sessions()

        assert sessions
        # 自举 401 后走了进程兜底，业务请求带上了从进程环境读到的凭据
        assert agent.paths[-1] == "/session"
        assert agent.requests[-1].headers["Authorization"] == _basic("opencode", "s3cret")

    asyncio.run(scenario())


def test_bootstrap_401_fallback_disabled_raises(monkeypatch):
    async def scenario() -> None:
        agent = FakeAgent(auth_status=401)
        monkeypatch.setattr("app.agent_client.find_server_credentials", lambda base_url: None)
        settings = _settings(agent_auth_process_lookup=False)
        async with AgentClient(settings, transport=agent.transport()) as client:
            with pytest.raises(AgentApiError) as excinfo:
                await client.list_sessions()

        assert excinfo.value.status_code == 401
        assert "AGENT_PASSWORD" in str(excinfo.value)

    asyncio.run(scenario())


def test_bootstrap_404_degrades_to_unauthenticated():
    async def scenario() -> None:
        agent = FakeAgent(password="")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/testagent/server/auth":
                agent.requests.append(request)
                return httpx.Response(404, json={"name": "NotFound"})
            return agent.handler(request)

        async with AgentClient(_settings(), transport=httpx.MockTransport(handler)) as client:
            sessions = await client.list_sessions()

        assert sessions

    asyncio.run(scenario())


def test_bootstrap_server_error_raises():
    async def scenario() -> None:
        agent = FakeAgent(auth_status=500)
        async with AgentClient(_settings(), transport=agent.transport()) as client:
            with pytest.raises(AgentApiError) as excinfo:
                await client.list_sessions()

        assert excinfo.value.status_code == 500
        assert "认证凭据" in str(excinfo.value)
        assert "/session" not in agent.paths

    asyncio.run(scenario())


def test_auth_mode_reflects_settings():
    assert _settings().agent_auth_mode == "bootstrap"
    assert _settings(agent_password="p").agent_auth_mode == "password"
    assert _settings(agent_auth_token="t").agent_auth_mode == "token"
    assert _settings(agent_auth_bootstrap=False).agent_auth_mode == "none"


def test_masked_reports_auth_mode_without_secret():
    secret = "sup3r-secret-value"
    data = _settings(agent_password=secret).masked()
    assert data["agent"]["authMode"] == "password"
    assert data["agent"]["passwordSet"] is True
    assert secret not in json.dumps(data)

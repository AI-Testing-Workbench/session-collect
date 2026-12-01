"""testagent agent HTTP 客户端（仅 Python 标准库）。

覆盖：鉴权自举、会话列表游标分页、运行中状态查询、会话导出（含老版本回退）。
会话接口语义与旧版采集服务一致，见 testagent-core / testagent-kilo HTTP routes。
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from config import Settings
from process_auth import find_server_credentials

logger = logging.getLogger(__name__)

_RETRYABLE = {408, 425, 429, 500, 502, 503, 504}


class AgentApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, url: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url


@dataclass(slots=True)
class _Response:
    status: int
    headers: Mapping[str, str]
    body: bytes


class AgentClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._auth_header: str | None = None
        self._auth_resolved = False

    # ------------------------------------------------------------------ #
    def _build_url(self, path: str, params: dict[str, str] | None = None) -> str:
        base = self.settings.agent_base_url.rstrip("/")
        url = base + path
        if params:
            parts = list(urlparse(url))
            query = urlencode(params)
            parts[4] = query
            url = urlunparse(parts)
        return url

    def _auth_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        if self.settings.agent_password:
            credential = f"{self.settings.agent_username}:{self.settings.agent_password}"
            token = base64.b64encode(credential.encode("utf-8")).decode("ascii")
            return {"Authorization": "Basic " + token}
        if self.settings.agent_token:
            return {"Authorization": "Basic " + self.settings.agent_token}
        if self.settings.agent_auth_bootstrap or self.settings.agent_auth_process_lookup:
            if not self._auth_resolved or force_refresh:
                self._auth_header = self._fetch_auth_header(force_refresh=force_refresh)
                self._auth_resolved = True
            return {"Authorization": self._auth_header} if self._auth_header else {}
        return {}

    @property
    def _can_refresh_auth(self) -> bool:
        """只有运行期可重新获取凭据的模式（bootstrap / 进程兜底）才刷新。"""

        if self.settings.agent_password or self.settings.agent_token:
            return False
        return self.settings.agent_auth_bootstrap or self.settings.agent_auth_process_lookup

    def _fetch_auth_header(self, *, force_refresh: bool = False) -> str | None:
        """获取 agent 的 Basic 凭据头。

        优先级：自举接口 → 本机 testagent 进程环境变量。

        * 自举接口返回 ``token``：直接作为 Basic 凭据；
        * 自举接口返回 ``token=null``：服务端未设密码，无需鉴权；
        * 自举接口 401/403/404：回退读取监听 agent 端口的 testagent 进程环境变量
          ``OPENCODE_SERVER_PASSWORD``（仅 Windows，旧版核心没有自举接口时尤其有用）；
        * 两者都失败：404 按免鉴权继续，401/403 抛错并给出可操作的提示。
        """

        path = self.settings.agent_auth_path
        url = self._build_url(path)
        bootstrap_failure: str | None = None

        # 刷新凭据时优先读本机进程环境变量：自举接口可能返回缓存的旧凭据，
        # 而进程里的 OPENCODE_SERVER_PASSWORD 才是 agent 当前真实使用的密码。
        if force_refresh and self.settings.agent_auth_process_lookup:
            try:
                header = find_server_credentials(self.settings.agent_base_url)
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取 agent 进程凭据失败: %s", exc)
                header = None
            if header:
                logger.info("已通过本机 testagent 进程环境变量刷新 agent 凭据")
                return header

        if self.settings.agent_auth_bootstrap:
            try:
                with urlopen(
                    Request(url, headers={"Accept": "application/json"}),
                    timeout=self.settings.agent_timeout_seconds,
                ) as response:
                    body = response.read()
                data = json.loads(body.decode("utf-8")) if body else {}
            except HTTPError as exc:
                if exc.code in (401, 403, 404):
                    bootstrap_failure = f"{path} 返回 {exc.code}"
                    logger.warning(
                        "agent 自举接口 %s 返回 %d（未拿到 token），尝试进程环境变量兜底",
                        path,
                        exc.code,
                    )
                else:
                    raise AgentApiError(
                        f"获取 agent 认证凭据失败: HTTP {exc.code}", status_code=exc.code, url=url
                    ) from exc
            except (URLError, OSError, ValueError) as exc:
                raise AgentApiError(f"获取 agent 认证凭据失败: {exc}", url=url) from exc
            else:
                token = data.get("token") if isinstance(data, dict) else None
                if token:
                    logger.info("已从 %s 获取 agent 认证凭据", path)
                    return "Basic " + str(token)
                logger.info("agent 未设置服务端密码（%s 返回 token=null），无需鉴权头", path)
                return None

        # 兜底：读取本机监听 agent 端口的 testagent 进程环境变量
        if self.settings.agent_auth_process_lookup:
            try:
                header = find_server_credentials(self.settings.agent_base_url)
            except Exception as exc:  # noqa: BLE001 - 兜底失败不应中断主流程
                logger.warning("读取 agent 进程凭据失败: %s", exc)
                header = None
            if header:
                logger.info("已通过本机 testagent 进程环境变量获取 agent 凭据")
                return header

        if bootstrap_failure is None:
            logger.info("agent 鉴权自举未启用且无进程兜底，按免鉴权继续")
            return None
        if bootstrap_failure.endswith("返回 404"):
            logger.warning(
                "agent 未提供 %s（404），且进程兜底未取到凭据，将不带鉴权头继续", path
            )
            return None
        raise AgentApiError(
            f"获取 agent 认证凭据失败: {bootstrap_failure}（进程兜底也未取到凭据）；"
            "请显式配置 AGENT_PASSWORD / AGENT_TOKEN，或开启 AGENT_AUTH_PROCESS_LOOKUP",
            status_code=int(bootstrap_failure.rsplit(" ", 1)[-1]),
            url=url,
        )

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
        _auth_retried: bool = False,
    ) -> _Response:
        url = self._build_url(path, params)
        headers = {"Accept": "application/json"}
        headers.update(self._auth_headers())
        if self.settings.agent_directory:
            headers["x-opencode-directory"] = quote(self.settings.agent_directory, safe="")
        if body is not None:
            headers["Content-Type"] = content_type or "application/json"
        request = Request(url, data=body, method=method, headers=headers)

        attempt = 0
        while True:
            attempt += 1
            try:
                with urlopen(request, timeout=self.settings.agent_timeout_seconds) as response:
                    return _Response(response.status, dict(response.headers.items()), response.read())
            except HTTPError as exc:
                payload = exc.read()
                if exc.code == 401 and self._can_refresh_auth and not _auth_retried:
                    logger.info("agent 返回 401，重新获取凭据后重试: %s", path)
                    try:
                        self._auth_headers(force_refresh=True)
                    except AgentApiError as exc:
                        logger.warning("重新获取 agent 认证凭据失败: %s", exc)
                    return self._request_raw(
                        method, path, params=params, body=body, content_type=content_type, _auth_retried=True
                    )
                if exc.code in _RETRYABLE and attempt < self.settings.agent_retries:
                    time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))
                    continue
                return _Response(exc.code, dict(exc.headers.items()), payload)
            except (URLError, OSError) as exc:
                if attempt >= self.settings.agent_retries:
                    raise AgentApiError(f"请求 agent 失败: {exc}", url=url) from exc
                time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> Any:
        response = self._request_raw(method, path, params=params)
        if response.status >= 400:
            raise AgentApiError(
                f"agent 接口 {method} {path} 返回 {response.status}: {response.body[:200]!r}",
                status_code=response.status,
                url=self._build_url(path, params),
            )
        if not response.body:
            return None
        try:
            return json.loads(response.body.decode("utf-8"))
        except ValueError as exc:
            raise AgentApiError(
                f"agent 接口返回非 JSON: {path}",
                status_code=response.status,
                url=self._build_url(path, params),
            ) from exc

    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_list(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("sessions", "items", "data"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _updated_ms(item: Mapping[str, Any]) -> int:
        time_info = item.get("time")
        if isinstance(time_info, Mapping):
            value = time_info.get("updated")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return int(value)
        return 0

    def list_sessions_paged(
        self,
        *,
        since_ms: int,
        end_ms: int | None = None,
        page_size: int = 100,
        max_pages: int = 200,
    ) -> tuple[list[dict[str, Any]], bool]:
        """分页拉取窗口内会话；返回 (会话列表, 是否使用了分页接口)。"""
        size = max(1, page_size)
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: int | None = None
        fallback = False
        previous_cursor: int | None = None

        for _ in range(max(1, max_pages)):
            params = {"limit": str(size)}
            if cursor is None:
                params["start"] = str(int(since_ms))
            else:
                params["cursor"] = str(int(cursor))
            if self.settings.agent_directory:
                params["directory"] = self.settings.agent_directory

            response = self._request_raw("GET", "/experimental/session", params=params)
            if response.status in (404, 405, 501):
                fallback = True
                break
            if response.status >= 400:
                raise AgentApiError(
                    f"agent 接口 GET /experimental/session 返回 {response.status}",
                    status_code=response.status,
                )
            try:
                data = json.loads(response.body.decode("utf-8")) if response.body else []
            except ValueError as exc:
                raise AgentApiError("agent /experimental/session 返回非 JSON") from exc
            page = self._extract_list(data)
            if not page:
                break

            for item in page:
                session_id = str(item.get("id") or "")
                if not session_id or session_id in seen:
                    continue
                updated = self._updated_ms(item)
                if end_ms is not None and updated and updated > end_ms:
                    continue
                if updated and updated < since_ms:
                    continue
                seen.add(session_id)
                collected.append(item)

            raw_next = response.headers.get("x-next-cursor") or response.headers.get("X-Next-Cursor")
            try:
                next_cursor = int(raw_next) if raw_next is not None else None
            except (TypeError, ValueError):
                next_cursor = None
            if next_cursor is None or next_cursor == previous_cursor:
                break
            previous_cursor = next_cursor
            cursor = next_cursor

        if fallback:
            logger.warning("experimental 分页接口不可用，回退到 /session 单页拉取（可能漏扫）")
            params = {"limit": str(size), "start": str(int(since_ms))}
            if self.settings.agent_directory:
                params["directory"] = self.settings.agent_directory
            data = self._request_json("GET", "/session", params=params)
            for item in self._extract_list(data):
                session_id = str(item.get("id") or "")
                if not session_id or session_id in seen:
                    continue
                updated = self._updated_ms(item)
                if end_ms is not None and updated and updated > end_ms:
                    continue
                seen.add(session_id)
                collected.append(item)
        return collected, not fallback

    def session_status(self) -> tuple[dict[str, dict[str, Any]], bool]:
        try:
            data = self._request_json("GET", "/session/status")
        except AgentApiError as exc:
            logger.warning("查询会话状态失败，按状态未知处理: %s", exc)
            return {}, False
        if not isinstance(data, dict):
            return {}, False
        return {str(key): value for key, value in data.items() if isinstance(value, dict)}, True

    def export_session(self, session_id: str) -> dict[str, Any]:
        safe_id = quote(session_id, safe="")
        try:
            data = self._request_json("GET", f"/session/{safe_id}/export")
            if isinstance(data, dict) and isinstance(data.get("messages"), list):
                return data
        except AgentApiError as exc:
            # 老版本核心没有 /export 路由时，Web UI 会返回 200 + text/html 页面。
            # 这类“非 JSON 响应”与 4xx 一样都视为不支持，必须回退到 get+message。
            unsupported = exc.status_code in (400, 404, 405, 501) or "非 JSON" in str(exc)
            if not unsupported:
                raise
            logger.debug("会话 %s 不支持 export，回退到 get+message: %s", session_id, exc)
        info = self._request_json("GET", f"/session/{safe_id}")
        messages = self._request_json("GET", f"/session/{safe_id}/message")
        return {
            "info": info if isinstance(info, dict) else {},
            "messages": [item for item in messages if isinstance(item, dict)] if isinstance(messages, list) else [],
        }

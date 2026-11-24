"""testagent agent（opencode server）的 HTTP 查询客户端。

对应接口（见 testagent-core ``packages/opencode/src/server/routes/instance/httpapi``）：

===================================  ==========================================
``GET  /session``                    会话列表，支持 ``start``(毫秒)/``limit``
``GET  /session/status``             运行中会话状态（busy/retry，仅非 idle 才有）
``GET  /session/{id}``               单个会话信息
``GET  /session/{id}/message``       会话全部消息（含 parts）
``GET  /session/{id}/export``        会话归档 ``{info, messages}``（首选）
===================================  ==========================================

鉴权与路由约定同 testagent：``Authorization: Basic base64(user:pass)``（未设置
密码时可省略），以及 ``x-opencode-directory: <percent-encoded dir>`` 指定会话
所在的实例目录。

凭据来源按优先级（见 ``Settings.agent_auth_mode``）：

1. ``AGENT_PASSWORD`` / ``OPENCODE_SERVER_PASSWORD`` —— 自己拼 Basic 头；
2. ``AGENT_AUTH_TOKEN`` —— 直接给 base64(user:pass)，等价分享链接里的 ``auth_token``；
3. ``GET /testagent/server/auth`` —— 服务端提供的自举接口，返回
   ``{"username": "...", "token": "<base64(user:pass)> | null"}``，本机回环地址
   （或服务端设了 ``TESTAGENT_SERVER_AUTH_PUBLIC=1``）可免凭据访问；
   token 为 null 表示服务端没设密码，此时不需要任何鉴权头。

自举得到的凭据会缓存；遇到 401 时自动丢弃缓存并重新获取一次。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings
from .process_auth import find_server_credentials

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class AgentApiError(RuntimeError):
    """agent 接口调用失败。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.body = body


class AgentClient:
    """轻量 async 客户端，可复用于多次扫描。"""

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        # 自举拿到的 Basic 凭据（形如 "Basic xxx"）；None 表示"不需要鉴权"
        self._auth_header: str | None = None
        self._auth_resolved = False
        self._auth_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    async def __aenter__(self) -> "AgentClient":
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is not None:
            return
        headers = {"Accept": "application/json"}
        if self._settings.agent_directory:
            # agent 端只在 header 含 "%" 时才 decode，因此统一 percent-encode
            headers["x-opencode-directory"] = quote(self._settings.agent_directory, safe="")
        # 注意：Authorization 不在这里固定，改为每次请求前按需解析（自举/刷新凭据）
        self._client = httpx.AsyncClient(
            base_url=self._settings.agent_base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(self._settings.agent_timeout_seconds),
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def base_url(self) -> str:
        return self._settings.agent_base_url

    # ------------------------------------------------------------------ #
    # 鉴权：密码 → 静态令牌 → bootstrap 接口自举
    # ------------------------------------------------------------------ #
    @property
    def auth_mode(self) -> str:
        return self._settings.agent_auth_mode

    @property
    def _can_refresh_auth(self) -> bool:
        """只有运行期可重新获取凭据的模式（bootstrap / 进程兜底）才能刷新。"""

        if self._settings.agent_password or self._settings.agent_auth_token:
            return False
        return self._settings.agent_auth_bootstrap or self._settings.agent_auth_process_lookup

    async def _auth_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """返回本次请求要带的鉴权头（可能为空表）。"""

        password = self._settings.agent_password
        if password:
            credential = f"{self._settings.agent_username}:{password}"
            return {"Authorization": "Basic " + _b64(credential)}
        if self._settings.agent_auth_token:
            return {"Authorization": "Basic " + self._settings.agent_auth_token}
        if self._settings.agent_auth_bootstrap or self._settings.agent_auth_process_lookup:
            async with self._auth_lock:
                if not self._auth_resolved or force_refresh:
                    self._auth_header = await self._fetch_auth_header()
                    self._auth_resolved = True
                return {"Authorization": self._auth_header} if self._auth_header else {}
        return {}

    async def _fetch_auth_header(self) -> str | None:
        """获取 agent 的 Basic 凭据头。

        优先调 ``GET {agent_auth_path}`` 自举（可通过 ``agent_auth_bootstrap``
        关闭）；该接口不可用（404/401/403，旧版核心没有此路由）时，回退到读取
        本机 testagent 进程环境变量里的 ``OPENCODE_SERVER_PASSWORD``。

        返回 ``None`` 表示无需鉴权头（服务端未设密码 / 拿不到凭据时交给后续
        请求的 401 提示）；自举失败且兜底失败时抛 :class:`AgentApiError`。
        """

        if self._client is None:
            await self.start()
        assert self._client is not None

        path = self._settings.agent_auth_path
        bootstrap_failure: str | None = None

        if self._settings.agent_auth_bootstrap:
            try:
                response = await self._client.get(path)
            except httpx.HTTPError as exc:
                raise AgentApiError(
                    f"获取 agent 认证凭据失败（{path}）: {exc}",
                    url=str(exc.request.url) if exc.request else None,
                ) from exc

            if response.status_code >= 400:
                bootstrap_failure = f"{path} 返回 {response.status_code}"
            else:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise AgentApiError(
                        f"agent 认证凭据响应不是 JSON: {path}",
                        status_code=response.status_code,
                        url=str(response.url),
                        body=response.text[:500],
                    ) from exc

                token = data.get("token") if isinstance(data, dict) else None
                if token:
                    username = (
                        data.get("username") if isinstance(data, dict) else None
                    ) or self._settings.agent_username
                    logger.info("已从 %s 获取 agent 认证凭据（username=%s）", path, username)
                    return "Basic " + str(token)
                logger.info("agent 未设置服务端密码（%s 返回 token=null），无需鉴权头", path)
                return None

        # ---- 兜底：读本机 testagent 进程的环境变量（仅 Windows） ----
        if self._settings.agent_auth_process_lookup:
            header = await asyncio.to_thread(find_server_credentials, self._settings.agent_base_url)
            if header:
                return header

        if bootstrap_failure is None:
            # bootstrap 被关闭：静默走"不鉴权"，由后续请求的 401 提示排查
            return None
        if bootstrap_failure.endswith("返回 404"):
            logger.warning("agent 未提供 %s 接口（404），且进程兜底未取到凭据，将不带鉴权头继续", path)
            return None
        raise AgentApiError(
            f"获取 agent 认证凭据失败: {bootstrap_failure}"
            f"（自举接口不可用且进程兜底未取到密码；请显式配置 AGENT_PASSWORD / AGENT_AUTH_TOKEN）",
            status_code=int(bootstrap_failure.rsplit(" ", 1)[-1]),
            url=None,
            body=None,
        )

    # ------------------------------------------------------------------ #
    async def _request(self, method: str, path: str, *, params: dict[str, str] | None = None) -> Any:
        if self._client is None:
            await self.start()
        assert self._client is not None

        attempts = max(1, self._settings.agent_retries)
        attempt = 1
        auth_retried = False
        while True:
            headers = await self._auth_headers()
            try:
                response = await self._client.request(method, path, params=params, headers=headers or None)
            except httpx.HTTPError as exc:
                error = AgentApiError(
                    f"请求 agent 失败: {exc}", url=str(exc.request.url) if exc.request else None
                )
                if attempt < attempts:
                    attempt += 1
                    await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                    continue
                raise error from exc

            # 凭据过期/被换掉：丢弃缓存重新自举一次（不消耗重试次数）
            if response.status_code == 401 and self._can_refresh_auth and not auth_retried:
                auth_retried = True
                logger.info("agent 返回 401，重新获取认证凭据后重试: %s", path)
                try:
                    await self._auth_headers(force_refresh=True)
                except AgentApiError as exc:
                    logger.warning("重新获取 agent 认证凭据失败: %s", exc)
                continue

            if response.status_code < 400:
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError as exc:  # 非 JSON 响应
                    raise AgentApiError(
                        f"agent 返回非 JSON 响应: {path}",
                        status_code=response.status_code,
                        url=str(response.url),
                        body=response.text[:500],
                    ) from exc

            body = response.text[:500]
            message = f"agent 接口 {method} {path} 返回 {response.status_code}"
            if response.status_code == 401:
                message += (
                    "（鉴权失败：请设置 AGENT_PASSWORD / AGENT_AUTH_TOKEN，"
                    f"或让本机可免凭据访问 {self._settings.agent_auth_path}）"
                )
            error = AgentApiError(
                message,
                status_code=response.status_code,
                url=str(response.url),
                body=body,
            )
            if response.status_code in _RETRYABLE_STATUS and attempt < attempts:
                attempt += 1
                await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                continue
            raise error

    # ------------------------------------------------------------------ #
    async def list_sessions(self, *, since_ms: int | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """按 ``time.updated`` 倒序返回会话列表。"""

        effective_limit = limit or self._settings.agent_list_limit
        params: dict[str, str] = {"limit": str(effective_limit)}
        if since_ms:
            params["start"] = str(int(since_ms))
        if self._settings.agent_directory:
            params["directory"] = self._settings.agent_directory

        data = await self._request("GET", "/session", params=params)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]

        # 兜底：部分版本可能包了一层
        if isinstance(data, dict):
            for key in ("sessions", "items", "data"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    async def list_sessions_paged(
        self,
        *,
        since_ms: int,
        page_size: int | None = None,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        """分页拉取 ``since_ms`` 之后的全部会话，覆盖完整扫描窗口。

        core 的普通 ``/session`` 只支持 ``start``（time.updated 下界）+ ``limit``
        降序，无法向前翻页；``/experimental/session`` 额外支持 ``cursor``
        （time.updated < cursor），并用响应头 ``x-next-cursor`` 返回下一页游标。
        因此这里走 experimental 路由做游标分页：

        * 第一页 ``start=since_ms``，后续页只带 ``cursor``；
        * 按 session id 去重（同一 updated 边界可能重复）；
        * 无 ``x-next-cursor`` 或页空即结束；``max_pages`` 防异常游标死循环。

        experimental 路由不可用时回退到普通 ``/session`` 单页，并告警可能漏扫。
        """
        size = max(1, page_size or self._settings.agent_list_limit)
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: int | None = None
        fallback = False

        for _ in range(max(1, max_pages)):
            params: dict[str, str] = {"limit": str(size)}
            if cursor is None:
                params["start"] = str(int(since_ms))
            else:
                params["cursor"] = str(int(cursor))
            if self._settings.agent_directory:
                params["directory"] = self._settings.agent_directory

            try:
                response = await self._request_raw("GET", "/experimental/session", params=params)
            except AgentApiError as exc:
                if "experimental/session" in str(exc) and exc.status_code in (404, 405, 501):
                    fallback = True
                    break
                raise

            page = self._extract_list(response.json() if response.content else None)
            if not page:
                break
            for item in page:
                session_id = str(item.get("id") or "")
                if session_id and session_id in seen:
                    continue
                if session_id:
                    seen.add(session_id)
                collected.append(item)

            next_cursor = response.headers.get("x-next-cursor")
            try:
                cursor = int(next_cursor) if next_cursor is not None else None
            except ValueError:
                cursor = None
            if cursor is None:
                break

        if fallback:
            logger.warning(
                "experimental 分页接口不可用，回退到 /session 单页拉取（窗口可能未覆盖完整）"
            )
            return await self.list_sessions(since_ms=since_ms, limit=size)
        return collected

    async def _request_raw(self, method: str, path: str, *, params: dict[str, str] | None = None) -> Any:
        """与 :meth:`_request` 同语义，但保留原始响应（读取分页响应头）。"""
        if self._client is None:
            await self.start()
        assert self._client is not None

        attempts = max(1, self._settings.agent_retries)
        attempt = 1
        auth_retried = False
        while True:
            headers = await self._auth_headers()
            try:
                response = await self._client.request(method, path, params=params, headers=headers or None)
            except httpx.HTTPError as exc:
                if attempt < attempts:
                    attempt += 1
                    await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                    continue
                raise AgentApiError(
                    f"请求 agent 失败: {exc}", url=str(exc.request.url) if exc.request else None
                ) from exc

            if response.status_code == 401 and self._can_refresh_auth and not auth_retried:
                auth_retried = True
                try:
                    await self._auth_headers(force_refresh=True)
                except AgentApiError:
                    pass
                continue

            if response.status_code < 400:
                return response

            body = response.text[:500]
            error = AgentApiError(
                f"agent 接口 {method} {path} 返回 {response.status_code}: {body}",
                status_code=response.status_code,
                url=str(response.url),
                body=body,
            )
            if response.status_code in _RETRYABLE_STATUS and attempt < attempts:
                attempt += 1
                await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                continue
            raise error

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

    async def session_status(self) -> tuple[dict[str, dict[str, Any]], bool]:
        """返回 (非 idle 的会话状态映射, 是否查询成功)。

        接口异常时返回 ``({}, False)``：调用方需要区分"全部空闲"和"状态未知"，
        后者不应把未收尾的会话当作异常上报。
        """

        try:
            data = await self._request("GET", "/session/status")
        except AgentApiError as exc:
            logger.warning("查询 session 状态失败，将按状态未知处理: %s", exc)
            return {}, False
        if not isinstance(data, dict):
            return {}, False
        return {str(key): value for key, value in data.items() if isinstance(value, dict)}, True

    async def get_session(self, session_id: str) -> dict[str, Any]:
        data = await self._request("GET", f"/session/{quote(session_id, safe='')}")
        return data if isinstance(data, dict) else {}

    async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/session/{quote(session_id, safe='')}/message")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def export_session(self, session_id: str) -> dict[str, Any]:
        """优先用 ``/export`` 一次拿到 info+messages，老版本回退到两个接口拼接。

        老版本核心没有 ``/export`` 路由时，Web UI 会兜底返回 HTML 页（200 +
        ``text/html``），解析成 JSON 会失败 —— 这类"非 JSON 响应"同样视为
        不支持，走 ``get + message`` 回退。
        """

        safe_id = quote(session_id, safe="")
        try:
            data = await self._request("GET", f"/session/{safe_id}/export")
            if isinstance(data, dict) and isinstance(data.get("messages"), list):
                return data
        except AgentApiError as exc:
            unsupported = exc.status_code in (400, 404, 405, 501) or "非 JSON" in str(exc)
            if not unsupported:
                raise
            logger.debug("会话 %s 不支持 export 接口，回退到 get+message: %s", session_id, exc)

        info = await self.get_session(session_id)
        messages = await self.get_messages(session_id)
        return {"info": info, "messages": messages}

    # ------------------------------------------------------------------ #
    async def list_completed_sessions(
        self,
        *,
        since_ms: int | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """返回"已完成（空闲）"的会话列表，以及被跳过的运行中会话数量。

        这里的"已完成"是轻量判定：不在 busy/retry 状态即视为已结束；
        深度校验（消息是否正常收尾）由扫描流程完成。
        """

        sessions = await self.list_sessions(since_ms=since_ms, limit=limit)
        status_map, _ = await self.session_status()
        completed: list[dict[str, Any]] = []
        skipped = 0
        for item in sessions:
            session_id = str(item.get("id") or "")
            status = status_map.get(session_id)
            if status and status.get("type") in ("busy", "retry"):
                skipped += 1
                continue
            completed.append(item)
        return completed, skipped

    async def probe(self) -> bool:
        try:
            await self._request("GET", "/session", params={"limit": "1"})
            return True
        except AgentApiError:
            return False


def _b64(value: str) -> str:
    import base64

    return base64.b64encode(value.encode("utf-8")).decode("ascii")

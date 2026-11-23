"""回调上报：把命中的 session 以 HTTP POST 方式推给外部接口。

上报体（camelCase，与 agent 的字段风格保持一致）：

.. code-block:: json

    {
      "source": "session-collection",
      "version": "0.1.0",
      "sandboxId": "sbx-123",
      "sessionIds": ["ses_a", "ses_b"],
      "count": 2,
      "matchTypeCounts": {"abnormal": 1, "tool_error_rate": 2},
      "scanId": "20261116T094800-1",
      "scanAt": 1763257680000,
      "sessions": [ { ...SessionAnalysis... } ]
    }

未配置 ``REPORT_CALLBACK_URL`` 或 ``REPORT_DRY_RUN=true`` 时只组装 payload 不发送，
返回 ``skipped/dryRun`` 结果，方便先联调再接入真实回调地址。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

import httpx

from . import __version__
from .config import Settings
from .models import SendResult, SessionAnalysis

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
_MAX_BODY_PREVIEW = 500


def build_payload(
    *,
    settings: Settings,
    sessions: Iterable[SessionAnalysis],
    scan_at: int,
    scan_id: str,
) -> dict[str, Any]:
    """组装上报体：沙箱 ID + 所有命中 session ID + 明细。"""

    items = list(sessions)
    match_counts: dict[str, int] = {}
    for item in items:
        for match in item.match_types:
            match_counts[match] = match_counts.get(match, 0) + 1

    return {
        "source": "session-collection",
        "version": __version__,
        "sandboxId": settings.sandbox_id,
        "sessionIds": [item.session_id for item in items],
        "count": len(items),
        "matchTypeCounts": match_counts,
        "scanId": scan_id,
        "scanAt": scan_at,
        "sessions": [item.to_dict() for item in items],
    }


class CallbackReporter:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._settings.report_callback_url) and not self._settings.report_dry_run

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if self._settings.report_callback_token:
                headers["Authorization"] = f"Bearer {self._settings.report_callback_token}"
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._settings.report_callback_timeout_seconds),
                headers=headers,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send(self, payload: dict[str, Any], *, dry_run: bool | None = None) -> SendResult:
        effective_dry_run = self._settings.report_dry_run if dry_run is None else dry_run
        url = self._settings.report_callback_url

        if not url or effective_dry_run:
            logger.info(
                "业务回调未发送（%s，不影响 session-manager 入库）: sessions=%s sandboxId=%s",
                "dry-run" if effective_dry_run else "未配置 REPORT_CALLBACK_URL，属可选项",
                payload.get("sessionIds"),
                payload.get("sandboxId"),
            )
            return SendResult(ok=True, skipped=True, dry_run=True)

        client = await self._ensure_client()
        attempts = max(1, self._settings.report_callback_retries)
        last_error: str | None = None

        for attempt in range(1, attempts + 1):
            try:
                response = await client.post(url, json=payload)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < attempts:
                    await asyncio.sleep(min(2**attempt * 0.3, 5.0))
                    continue
                logger.error("回调上报失败（网络错误，已重试 %s 次）: %s", attempts, last_error)
                return SendResult(ok=False, attempts=attempt, error=last_error)

            body = response.text[:_MAX_BODY_PREVIEW] if response.content else ""
            if response.status_code < 400:
                logger.info(
                    "回调上报成功: status=%s sessions=%s",
                    response.status_code,
                    payload.get("sessionIds"),
                )
                return SendResult(ok=True, status_code=response.status_code, attempts=attempt, response_body=body)

            last_error = f"HTTP {response.status_code}: {body}"
            if response.status_code in _RETRYABLE_STATUS and attempt < attempts:
                await asyncio.sleep(min(2**attempt * 0.3, 5.0))
                continue

            logger.error("回调上报失败: %s", last_error)
            return SendResult(
                ok=False,
                status_code=response.status_code,
                attempts=attempt,
                error=last_error,
                response_body=body,
            )

        return SendResult(ok=False, attempts=attempts, error=last_error or "unknown error")

"""session-manager 客户端：读取采集规则 + 回写采集数据。

对应 session-manager 的两个接口：

* ``GET  /api/v1/rules?enabledOnly=true`` —— 读取三类采集规则：
  ``state`` 类别按 core/kilo 的 IdleReason 解析成 :class:`StateRule`（状态规则），
  ``abnormal`` / ``success`` 类别转成本项目的 :class:`PatternRule`（正则证据规则），
  ``threshold`` 类别按 ``<metric><op><value>`` 解析成 :class:`MetricRule`（数据规则）；
  非法规则跳过并告警，三类规则任一命中即可采集；
* ``POST /api/v1/collections`` —— 把本轮命中的 session 分析结果批量入库
  （session-manager 侧按 sandboxId + sessionId upsert）。

规则拉取失败时不回退内置规则：扫描端按"没有规则就不命中"处理。
写入失败由调用方决定是否推进水位线。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Settings
from .metric_rules import MetricRule, extract_rule_fields, parse_metric_rule
from .models import SendResult, SessionAnalysis
from .patterns import PatternRule
from .session_state import StateRule, parse_state_rule

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


@dataclass(slots=True)
class FetchedRules:
    """从 session-manager 拉取到的采集规则解析结果（正则规则 + 数据规则）。"""

    abnormal: tuple[PatternRule, ...] = field(default_factory=tuple)
    success: tuple[PatternRule, ...] = field(default_factory=tuple)
    metrics: tuple[MetricRule, ...] = field(default_factory=tuple)
    states: tuple[StateRule, ...] = field(default_factory=tuple)

    @property
    def pattern_rules(self) -> tuple[PatternRule, ...]:
        return self.abnormal + self.success

    @property
    def total_count(self) -> int:
        return len(self.states) + len(self.pattern_rules) + len(self.metrics)

    def __bool__(self) -> bool:
        return bool(self.states) or bool(self.pattern_rules) or bool(self.metrics)


class ManagerApiError(RuntimeError):
    """session-manager 接口异常。"""

    def __init__(self, message: str, *, status_code: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class ManagerClient:
    """与 session-manager 服务交互的异步客户端。"""

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ #
    @property
    def enabled(self) -> bool:
        return self._settings.manager_enabled and bool(self._settings.manager_base_url)

    @property
    def base_url(self) -> str:
        return self._settings.manager_base_url

    async def start(self) -> None:
        if self._client is not None:
            return
        headers = {"Accept": "application/json"}
        if self._settings.manager_ingest_token:
            headers["Authorization"] = "Bearer " + self._settings.manager_ingest_token
        self._client = httpx.AsyncClient(
            base_url=self._settings.manager_base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(self._settings.manager_timeout_seconds),
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def aclose(self) -> None:
        await self.close()

    async def __aenter__(self) -> "ManagerClient":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------ #
    async def _request(self, method: str, path: str, *, json_body: Any = None) -> Any:
        if self._client is None:
            await self.start()
        assert self._client is not None

        attempts = max(1, self._settings.manager_retries)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = await self._client.request(method, path, json=json_body)
            except httpx.HTTPError as exc:
                last_error = ManagerApiError(f"请求 session-manager 失败: {exc}")
                if attempt < attempts:
                    await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                    continue
                raise last_error from exc

            if response.status_code < 400:
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError as exc:
                    raise ManagerApiError(
                        f"session-manager 返回非 JSON 响应: {path}",
                        status_code=response.status_code,
                        body=response.text[:500],
                    ) from exc

            error = ManagerApiError(
                f"session-manager 接口 {method} {path} 返回 {response.status_code}"
                + (f": {response.text[:300].strip()}" if response.text.strip() else ""),
                status_code=response.status_code,
                body=response.text[:500],
            )
            if response.status_code in _RETRYABLE_STATUS and attempt < attempts:
                last_error = error
                await asyncio.sleep(min(2**attempt * 0.2, 3.0))
                continue
            raise error

        raise last_error or ManagerApiError("请求 session-manager 失败")

    # ------------------------------------------------------------------ #
    async def fetch_enabled_rules(self) -> FetchedRules:
        """拉取启用的规则（``GET /api/v1/rules?enabledOnly=true``）。"""

        if self._client is None:
            await self.start()
        assert self._client is not None
        response = await self._client.get("/api/v1/rules", params={"enabledOnly": "true"})
        if response.status_code >= 400:
            raise ManagerApiError(
                f"session-manager 接口 GET /api/v1/rules 返回 {response.status_code}",
                status_code=response.status_code,
                body=response.text[:500],
            )
        return self._parse_rules(response.json())

    @staticmethod
    def _parse_rules(data: Any) -> FetchedRules:
        """把 manager 返回的规则列表解析成正则规则集 + 数据规则集。"""

        items: list[Any] = []
        if isinstance(data, dict):
            items = data.get("rules") or []
        elif isinstance(data, list):
            items = data

        abnormal: list[PatternRule] = []
        success: list[PatternRule] = []
        metrics: list[MetricRule] = []
        states: list[StateRule] = []

        for item in items:
            if not isinstance(item, dict):
                continue
            name, pattern, description, severity = extract_rule_fields(item)
            if not name or not pattern:
                continue
            category = item.get("category")

            if category == "state":
                rule = parse_state_rule(name, pattern, description=description, severity=severity)
                if rule is None:
                    logger.warning("跳过非法状态规则 %s: state=%s（应为 completed/user_abort/error/unfinished/empty）", name, pattern)
                    continue
                states.append(rule)
                continue

            if category == "threshold":
                rule = parse_metric_rule(name, pattern, description=description, severity=severity)
                if rule is None:
                    logger.warning("跳过非法数据规则 %s: pattern=%s（应为 <metric><op><value>，如 tool_error_rate>=0.05）", name, pattern)
                    continue
                metrics.append(rule)
                continue

            if category not in ("abnormal", "success"):
                logger.debug("忽略未知类别规则 %s（category=%s）", name, category)
                continue

            severity = severity if severity in ("error", "warning", "info") else "error"
            try:
                re.compile(pattern, re.IGNORECASE | re.MULTILINE)
            except re.error as exc:
                logger.warning("跳过非法正则规则 %s: %s", name, exc)
                continue
            rule_pattern = PatternRule(
                name=name,
                category=category,
                regex=pattern,
                description=description,
                severity=severity,  # type: ignore[arg-type]
            )
            (success if rule_pattern.category == "success" else abnormal).append(rule_pattern)

        return FetchedRules(
            abnormal=tuple(abnormal),
            success=tuple(success),
            metrics=tuple(metrics),
            states=tuple(states),
        )

    # ------------------------------------------------------------------ #
    async def submit_sessions(
        self,
        sessions: list[SessionAnalysis],
        *,
        scan_id: str,
        sandbox_id: str | None = None,
        collected_at: int | None = None,
    ) -> SendResult:
        """把命中的 session 分析结果批量写入 session-manager。"""

        if not sessions:
            return SendResult(ok=True, skipped=True)

        payload: dict[str, Any] = {
            "scanId": scan_id,
            "sandboxId": sandbox_id if sandbox_id is not None else self._settings.sandbox_id,
            "collectedAt": collected_at or int(time.time() * 1000),
            "sessions": [item.to_dict() for item in sessions],
        }
        try:
            data = await self._request("POST", "/api/v1/collections", json_body=payload)
        except ManagerApiError as exc:
            return SendResult(ok=False, error=str(exc), response_body=exc.body)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        accepted = data.get("accepted") if isinstance(data, dict) else None
        affected = data.get("affected") if isinstance(data, dict) else None
        logger.info("采集数据已写入 session-manager: accepted=%s affected=%s", accepted, affected)
        return SendResult(ok=True, status_code=200, response_body=str(data))

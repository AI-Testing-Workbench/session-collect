"""规则拉取、编译、沙箱过滤与热加载缓存。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from config import Settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Rule:
    id: str
    name: str
    pattern: str
    sandbox_ids: str
    schedule_iterval: int
    regex: re.Pattern[str]
    compiled_at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "pattern": self.pattern,
            "sandboxIds": self.sandbox_ids,
            "scheduleIerval": self.schedule_iterval,
            "enabled": True,
            "compiled": True,
            "compiledAt": self.compiled_at,
        }


@dataclass(slots=True)
class EffectiveInterval:
    """当前生效的扫描间隔及来源规则（seconds 为 0 表示用默认）。"""

    seconds: int
    rule_id: str | None = None
    rule_name: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "seconds": self.seconds,
            "ruleId": self.rule_id,
            "ruleName": self.rule_name,
        }


class ManageClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def get_rules(self) -> list[dict[str, Any]]:
        base = self.settings.manage_base_url.rstrip("/")
        url = base + "/api/v1/rules?" + urlencode({"enabledOnly": "true"})
        last_error: Exception | None = None
        for attempt in range(1, self.settings.manage_retries + 1):
            try:
                with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=self.settings.manage_timeout_seconds) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("returnCode") not in (None, "SUC0000"):
                    raise RuntimeError(f"manage 返回错误 {data.get('returnCode')}: {data.get('errorMsg')}")
                body = data.get("body") if isinstance(data, dict) else None
                rules = body.get("rules") if isinstance(body, dict) else data.get("rules") if isinstance(data, dict) else None
                return [item for item in rules if isinstance(item, dict)] if isinstance(rules, list) else []
            except (HTTPError, URLError, OSError, ValueError) as exc:
                last_error = exc
                if attempt < self.settings.manage_retries:
                    time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))
        raise RuntimeError(f"拉取规则失败: {last_error}")

    def store_collections(
        self,
        *,
        sandbox_id: str,
        user_id: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        base = self.settings.manage_base_url.rstrip("/")
        url = base + "/api/v1/collections"
        body = json.dumps(
            {"sandboxId": sandbox_id, "userId": user_id, "collections": rows},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(1, self.settings.manage_retries + 1):
            try:
                request = Request(
                    url,
                    data=body,
                    method="POST",
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                )
                with urlopen(request, timeout=self.settings.manage_timeout_seconds) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("returnCode") not in (None, "SUC0000"):
                    raise RuntimeError(f"manage 返回错误 {data.get('returnCode')}: {data.get('errorMsg')}")
                body = data.get("body") if isinstance(data, dict) else None
                return body if isinstance(body, dict) else data
            except HTTPError as exc:
                payload = exc.read()[:500].decode("utf-8", "replace")
                last_error = RuntimeError(f"HTTP {exc.code}: {payload}")
                if exc.code < 500 or attempt >= self.settings.manage_retries:
                    break
                time.sleep(min(2 ** (attempt - 1), 4.0))
            except (URLError, OSError, ValueError) as exc:
                last_error = exc
                if attempt < self.settings.manage_retries:
                    time.sleep(min(2 ** (attempt - 1), 4.0))
        raise RuntimeError(f"写入采集数据失败: {last_error}")


def sandbox_matches(rule: Rule, sandbox_id: str) -> bool:
    ids = [item.strip() for item in rule.sandbox_ids.split(",") if item.strip()]
    return not ids or sandbox_id in ids


def compile_rule(raw: Mapping[str, Any], sandbox_id: str) -> Rule | None:
    try:
        rule_id = str(raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        pattern = str(raw.get("pattern") or "")
        sandbox_ids = str(raw.get("sandboxIds") or raw.get("sandbox_ids") or "").strip()
        raw_interval = raw.get("scheduleIerval", raw.get("schedule_iterval", 0))
        schedule_iterval = int(raw_interval or 0) if not isinstance(raw_interval, bool) else 0
        if not rule_id or not name or not pattern:
            raise ValueError("规则缺少 id/name/pattern")
        regex = re.compile(pattern)
    except (TypeError, ValueError, re.error) as exc:
        logger.warning("跳过非法规则 %s: %s", raw.get("id"), exc)
        return None
    rule = Rule(
        id=rule_id,
        name=name,
        pattern=pattern,
        sandbox_ids=sandbox_ids,
        schedule_iterval=max(0, schedule_iterval),
        regex=regex,
        compiled_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    return rule if sandbox_matches(rule, sandbox_id) else None


class RuleCache:
    def __init__(self, settings: Settings, client: ManageClient | None = None) -> None:
        self.settings = settings
        self.client = client or ManageClient(settings)
        self._snapshot: tuple[Rule, ...] = ()
        self._lock = threading.RLock()
        self.last_ok_at: str | None = None
        self.failures = 0

    def refresh(self) -> int:
        try:
            raw = self.client.get_rules()
            compiled = [rule for item in raw if (rule := compile_rule(item, self.settings.sandbox_id)) is not None]
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.failures += 1
                count = len(self._snapshot)
            if self.failures % 10 == 1:
                logger.warning("规则刷新失败，沿用上一版 %d 条: %s", count, exc)
            else:
                logger.debug("规则刷新失败，沿用上一版 %d 条: %s", count, exc)
            return count
        with self._lock:
            self._snapshot = tuple(compiled)
            self.last_ok_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.failures = 0
            return len(self._snapshot)

    def snapshot(self) -> tuple[Rule, ...]:
        with self._lock:
            return self._snapshot

    def effective_interval(self, default_seconds: int) -> EffectiveInterval:
        """计算当前沙箱的定时扫描间隔。

        生效条件（三条同时满足）：规则配置了沙箱 ID 集合、配置了 schedule_iterval>0、
        当前沙箱在该集合中。沙箱过滤已在 compile_rule 完成，这里只需判断前两条。
        多条规则同时满足时取最小间隔，保证每条规则的定时要求都被满足。
        """
        best: Rule | None = None
        for rule in self.snapshot():
            if not rule.sandbox_ids or rule.schedule_iterval <= 0:
                continue
            if best is None or rule.schedule_iterval < best.schedule_iterval:
                best = rule
        if best is None:
            return EffectiveInterval(max(0, int(default_seconds)))
        return EffectiveInterval(best.schedule_iterval, best.id, best.name)

    def as_json(self) -> dict[str, Any]:
        rules = self.snapshot()
        return {
            "count": len(rules),
            "sandboxId": self.settings.sandbox_id,
            "rules": [rule.to_json() for rule in rules],
        }

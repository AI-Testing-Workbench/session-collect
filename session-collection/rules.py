"""规则拉取、编译、沙箱过滤与热加载缓存。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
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
    run_requested_time: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "pattern": self.pattern,
            "sandboxIds": self.sandbox_ids,
            "scheduleIerval": self.schedule_iterval,
            "runRequestedTime": self.run_requested_time,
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

    def get_rules_versioned(
        self, *, wait: int = 0, version: str = ""
    ) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
        """拉取规则；wait>0 时使用长轮询，规则、执行令牌或待扫描会话变化后立即返回。"""
        base = self.settings.manage_base_url.rstrip("/")
        query: dict[str, str] = {"enabledOnly": "true"}
        if wait > 0:
            query["wait"] = str(wait)
            if version:
                query["version"] = version
        url = base + "/api/v1/rules?" + urlencode(query)
        timeout = max(self.settings.manage_timeout_seconds, wait + 10) if wait > 0 else self.settings.manage_timeout_seconds
        last_error: Exception | None = None
        for attempt in range(1, self.settings.manage_retries + 1):
            try:
                with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("returnCode") not in (None, "SUC0000"):
                    raise RuntimeError(f"manage 返回错误 {data.get('returnCode')}: {data.get('errorMsg')}")
                body = data.get("body") if isinstance(data, dict) else None
                rules = body.get("rules") if isinstance(body, dict) else data.get("rules") if isinstance(data, dict) else None
                version_text = str(body.get("version") or "") if isinstance(body, dict) else ""
                scans = body.get("scans") if isinstance(body, dict) else None
                return (
                    [item for item in rules if isinstance(item, dict)] if isinstance(rules, list) else [],
                    version_text,
                    [item for item in scans if isinstance(item, dict)] if isinstance(scans, list) else [],
                )
            except (HTTPError, URLError, OSError, ValueError) as exc:
                last_error = exc
                if attempt < self.settings.manage_retries:
                    time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))
        raise RuntimeError(f"拉取规则失败: {last_error}")

    def get_rules(self) -> list[dict[str, Any]]:
        rules, _, _ = self.get_rules_versioned()
        return rules

    def _post_json(self, url: str, payload: dict[str, Any], action: str) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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
                inner = data.get("body") if isinstance(data, dict) else None
                return inner if isinstance(inner, dict) else data
            except HTTPError as exc:
                detail = exc.read()[:500].decode("utf-8", "replace")
                last_error = RuntimeError(f"HTTP {exc.code}: {detail}")
                if exc.code < 500 or attempt >= self.settings.manage_retries:
                    break
                time.sleep(min(2 ** (attempt - 1), 4.0))
            except (URLError, OSError, ValueError) as exc:
                last_error = exc
                if attempt < self.settings.manage_retries:
                    time.sleep(min(2 ** (attempt - 1), 4.0))
        raise RuntimeError(f"{action}: {last_error}")

    def store_collections(
        self,
        *,
        sandbox_id: str,
        user_id: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        base = self.settings.manage_base_url.rstrip("/")
        return self._post_json(
            base + "/api/v1/collections",
            {"sandboxId": sandbox_id, "userId": user_id, "collections": rows},
            "写入采集数据失败",
        )

    def ack_rule_run(
        self,
        *,
        rule_id: str,
        token: str,
        sandbox_id: str,
        status: str,
        stats: dict[str, Any],
        error: str = "",
    ) -> dict[str, Any]:
        base = self.settings.manage_base_url.rstrip("/")
        payload: dict[str, Any] = {
            "sandboxId": sandbox_id,
            "runRequestedTime": token,
            "status": status,
            "stats": stats,
        }
        if error:
            payload["error"] = error
        return self._post_json(
            base + "/api/v1/rules/" + quote(rule_id, safe="") + "/run/ack",
            payload,
            f"规则执行回执失败 #{rule_id}",
        )

    def ack_scan(
        self,
        *,
        scan_id: str,
        sandbox_id: str,
        status: str,
        stats: dict[str, Any],
        collection_id: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        base = self.settings.manage_base_url.rstrip("/")
        payload: dict[str, Any] = {
            "sandboxId": sandbox_id,
            "status": status,
            "stats": stats,
        }
        if collection_id:
            payload["collectionId"] = collection_id
        if error:
            payload["error"] = error
        return self._post_json(
            base + "/api/v1/scans/" + quote(scan_id, safe="") + "/ack",
            payload,
            f"会话扫描回执失败 #{scan_id}",
        )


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
        run_requested_time=str(raw.get("runRequestedTime") or raw.get("run_requested_time") or "").strip(),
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
        self.version = ""
        self.changed = False
        self._pending: dict[str, str] = {}
        self._seen: dict[str, str] = {}
        self._seen_path = Path(settings.state_dir) / "rule-runs.json"
        self._pending_scans: dict[str, dict[str, str]] = {}
        self._seen_scans: dict[str, str] = {}
        self._scan_path = Path(settings.state_dir) / "session-scans.json"
        self._load_seen()

    def _load_seen(self) -> None:
        try:
            if self._seen_path.is_file():
                data = json.loads(self._seen_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._seen = {str(key): str(value) for key, value in data.items() if value}
            if self._scan_path.is_file():
                extra = json.loads(self._scan_path.read_text(encoding="utf-8"))
                if isinstance(extra, dict):
                    self._seen_scans = {str(key): str(value) for key, value in extra.items() if value}
        except (OSError, ValueError) as exc:
            logger.warning("读取规则执行记录失败: %s", exc)
            return

    def _write_seen(self, path: Path, data: dict[str, str], label: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            temp.replace(path)
        except OSError as exc:
            logger.warning("写入%s失败: %s", label, exc)

    def _save_seen(self) -> None:
        self._write_seen(self._seen_path, self._seen, "规则执行记录")
        self._write_seen(self._scan_path, self._seen_scans, "会话扫描记录")

    def refresh(self, wait: int = 0) -> int:
        try:
            fetch = getattr(self.client, "get_rules_versioned", None)
            if callable(fetch):
                got = fetch(wait=wait, version=self.version)
                raw, version = got[0], got[1]
                scans = got[2] if len(got) > 2 and isinstance(got[2], list) else []
            else:
                raw = self.client.get_rules()  # type: ignore[attr-defined]
                version = ""
                scans = []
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
            self.changed = bool(version) and version != self.version
            if version:
                self.version = version
            valid = {rule.id for rule in compiled}
            tokens = {
                str(item.get("id") or "").strip(): str(item.get("runRequestedTime") or "").strip()
                for item in raw
                if isinstance(item, dict)
            }
            for rule_id in list(self._pending):
                if tokens.get(rule_id) != self._pending[rule_id]:
                    # 规则被删除/停用、或被新的执行请求替换：丢弃旧请求
                    self._pending.pop(rule_id, None)
            for rule_id, token in tokens.items():
                if not rule_id or not token or rule_id not in valid:
                    continue
                if self._seen.get(rule_id) == token:
                    continue
                if self._pending.get(rule_id) == token:
                    continue
                self._pending[rule_id] = token
                logger.info("收到规则立即执行请求: #%s", rule_id)
            asked = {
                str(item.get("id") or "").strip(): str(item.get("requestedTime") or "").strip()
                for item in scans
                if isinstance(item, dict)
            }
            for scan_id in list(self._pending_scans):
                if asked.get(scan_id) != self._pending_scans[scan_id].get("token"):
                    self._pending_scans.pop(scan_id, None)
            mine = self.settings.sandbox_id
            for item in scans:
                if not isinstance(item, dict):
                    continue
                scan_id = str(item.get("id") or "").strip()
                box = str(item.get("sandboxId") or "").strip()
                session_id = str(item.get("sessionId") or "").strip()
                token = str(item.get("requestedTime") or "").strip()
                if not scan_id or not session_id or not token or box != mine:
                    continue
                if self._seen_scans.get(scan_id) == token:
                    continue
                if self._pending_scans.get(scan_id, {}).get("token") == token:
                    continue
                self._pending_scans[scan_id] = {
                    "sandboxId": box,
                    "sessionId": session_id,
                    "token": token,
                }
                logger.info("收到会话扫描请求: #%s session=%s", scan_id, session_id)
            return len(self._snapshot)

    def pending_runs(self) -> list[tuple[str, str]]:
        with self._lock:
            return sorted(self._pending.items())

    def pending_scans(self) -> list[tuple[str, dict[str, str]]]:
        with self._lock:
            return sorted(self._pending_scans.items())

    def mark_scan_done(self, scan_id: str, token: str) -> None:
        with self._lock:
            current = self._pending_scans.get(scan_id)
            if current and current.get("token") == token:
                self._pending_scans.pop(scan_id, None)
            self._seen_scans[scan_id] = token
            self._save_seen()

    def mark_run_done(self, rule_id: str, token: str) -> None:
        with self._lock:
            if self._pending.get(rule_id) == token:
                self._pending.pop(rule_id, None)
            self._seen[rule_id] = token
            self._save_seen()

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
            "pendingScans": [{"id": scan_id, **item} for scan_id, item in self.pending_scans()],
        }

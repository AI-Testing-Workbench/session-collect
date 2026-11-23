"""扫描状态存储：记录扫描水位线与已上报的 session，避免重复上报。

落盘为单个 JSON 文件（原子写：临时文件 + ``os.replace``），默认
``data/state.json``，可用 ``STATE_FILE`` 覆盖。同一进程内用 ``asyncio.Lock``
串行化读写；单实例部署即可满足需求，多实例请改用外部存储。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_VERSION = 1
DEFAULT_RETENTION_DAYS = 30


class StateStore:
    def __init__(self, path: Path, *, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
        self._path = Path(path)
        self._retention_days = retention_days
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] = self._empty()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "lastScanStartedAt": None,
            "lastScanFinishedAt": None,
            "lastWindowStart": None,
            "reported": {},
        }

    # ------------------------------------------------------------------ #
    async def load(self) -> None:
        async with self._lock:
            if not self._path.exists():
                logger.info("状态文件不存在，使用空状态: %s", self._path)
                return
            try:
                raw = self._path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, ValueError) as exc:
                logger.warning("读取状态文件失败，使用空状态: %s", exc)
                return
            if isinstance(data, dict) and isinstance(data.get("reported"), dict):
                self._data = {**self._empty(), **data}
            else:
                logger.warning("状态文件格式异常，使用空状态: %s", self._path)

    async def save(self) -> None:
        async with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self._data, ensure_ascii=False, indent=2, sort_keys=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=str(self._path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_name, self._path)
            except OSError:
                Path(tmp_name).unlink(missing_ok=True)
                raise

    # ------------------------------------------------------------------ #
    # 水位线
    # ------------------------------------------------------------------ #
    def watermark_ms(
        self,
        *,
        lookback_hours: int,
        overlap_seconds: int,
        day_start_ms: int | None = None,
    ) -> int:
        """下一次扫描应覆盖的时间下界（毫秒）。

        只在上报成功时推进水位线，因此这里只看 ``lastScanFinishedAt``；失败
        的那一轮会重新覆盖同一时间窗，避免漏报。

        ``day_start_ms`` 非空时（"只扫当天"模式）会把下界钳到当天 00:00，
        即使上次扫描完成时间是昨天，也不会回扫昨天及更早的会话。
        """

        now_ms = int(time.time() * 1000)
        last = self._data.get("lastScanFinishedAt")
        if isinstance(last, (int, float)) and last > 0:
            window = int(last) - overlap_seconds * 1000
        else:
            window = now_ms - lookback_hours * 3600 * 1000
        if day_start_ms is not None and window < day_start_ms:
            return int(day_start_ms)
        return window

    def mark_scan(self, *, started_at: int, finished_at: int | None, window_start: int | None) -> None:
        self._data["lastScanStartedAt"] = started_at
        if finished_at is not None:
            self._data["lastScanFinishedAt"] = finished_at
        if window_start is not None:
            self._data["lastWindowStart"] = window_start

    # ------------------------------------------------------------------ #
    # 上报去重
    # ------------------------------------------------------------------ #
    def should_report(self, session_id: str, signature: str) -> bool:
        entry = self._data["reported"].get(session_id)
        if not isinstance(entry, dict):
            return True
        return entry.get("signature") != signature

    def mark_reported(
        self,
        *,
        session_id: str,
        signature: str,
        match_types: list[str],
        reported_at: int | None = None,
    ) -> None:
        self._data["reported"][session_id] = {
            "signature": signature,
            "matchTypes": list(match_types),
            "reportedAt": reported_at or int(time.time() * 1000),
        }

    def reported_count(self) -> int:
        return len(self._data["reported"])

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": self._data.get("version", STATE_VERSION),
            "lastScanStartedAt": self._data.get("lastScanStartedAt"),
            "lastScanFinishedAt": self._data.get("lastScanFinishedAt"),
            "lastWindowStart": self._data.get("lastWindowStart"),
            "reportedCount": self.reported_count(),
        }

    def prune(self, *, now_ms: int | None = None, retention_days: int | None = None) -> int:
        """清理过期的上报记录，返回删除条数。"""

        retention = (retention_days or self._retention_days) * 24 * 3600 * 1000
        cutoff = (now_ms or int(time.time() * 1000)) - retention
        reported: dict[str, Any] = self._data["reported"]
        stale = [
            key
            for key, entry in reported.items()
            if not isinstance(entry, dict) or int(entry.get("reportedAt") or 0) < cutoff
        ]
        for key in stale:
            reported.pop(key, None)
        return len(stale)

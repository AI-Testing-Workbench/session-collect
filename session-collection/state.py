"""按天去重文件：data/scanned/YYYY-MM-DD.jsonl。"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)


class DailyState:
    def __init__(self, state_dir: Path | str, *, dedup_by_updated: bool = True) -> None:
        self.base = Path(state_dir) / "scanned"
        self.base.mkdir(parents=True, exist_ok=True)
        self.dedup_by_updated = dedup_by_updated
        self._lock = threading.RLock()

    def today(self) -> str:
        return time.strftime("%Y-%m-%d")

    def path(self, day: str | None = None) -> Path:
        return self.base / f"{day or self.today()}.jsonl"

    def cleanup(self) -> None:
        today = f"{self.today()}.jsonl"
        with self._lock:
            for item in self.base.glob("*.jsonl"):
                if item.name != today:
                    try:
                        item.unlink()
                        logger.info("清理过期去重文件: %s", item)
                    except OSError as exc:
                        logger.warning("清理去重文件失败 %s: %s", item, exc)

    def load(self, day: str | None = None) -> dict[str, int]:
        path = self.path(day)
        records: dict[str, int] = {}
        if not path.is_file():
            return records
        with self._lock:
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                        session_id = str(data.get("id") or "")
                        if session_id:
                            records[session_id] = int(data.get("updated") or 0)
                    except (ValueError, TypeError, AttributeError):
                        continue
            except OSError as exc:
                logger.warning("读取去重文件失败 %s: %s", path, exc)
        return records

    def should_scan(self, item: Mapping[str, Any], records: Mapping[str, int], *, force: bool = False) -> bool:
        if force:
            return True
        session_id = str(item.get("id") or "")
        if not session_id:
            return False
        if session_id not in records:
            return True
        if not self.dedup_by_updated:
            return False
        updated = int(item.get("updated") or 0)
        return updated != records[session_id]

    def mark(self, entries: Iterable[tuple[str, int]]) -> None:
        entries = list(entries)
        if not entries:
            return
        path = self.path()
        lines = [
            json.dumps({"id": session_id, "updated": int(updated)}, ensure_ascii=False, separators=(",", ":"))
            for session_id, updated in entries
        ]
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
                handle.flush()

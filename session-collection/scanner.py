"""扫描编排：拉取会话、正则匹配、坐标聚合、批量写库与补采。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from typing import Any, Iterable, Mapping, Sequence

from agent import AgentClient
from config import Settings
from rules import ManageClient, Rule, RuleCache
from state import DailyState

logger = logging.getLogger(__name__)


class ScanInProgress(RuntimeError):
    pass


class BackfillRangeError(RuntimeError):
    pass


@dataclass(slots=True)
class RuleHit:
    rule_id: str
    rule_name: str
    coords: list[dict[str, Any]]


@dataclass(slots=True)
class RunStats:
    window_start_ms: int = 0
    window_end_ms: int = 0
    listed: int = 0
    scanned: int = 0
    skipped_dedup: int = 0
    skipped_busy: int = 0
    sessions_hit: int = 0
    rules_hit: int = 0
    inserted: int = 0
    updated: int = 0
    failed: int = 0
    duration_ms: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "windowStart": fmt_time(self.window_start_ms),
            "windowEnd": fmt_time(self.window_end_ms),
            "listed": self.listed,
            "scanned": self.scanned,
            "skippedDedup": self.skipped_dedup,
            "skippedBusy": self.skipped_busy,
            "sessionsHit": self.sessions_hit,
            "rulesHit": self.rules_hit,
            "inserted": self.inserted,
            "updated": self.updated,
            "failed": self.failed,
            "durationMs": self.duration_ms,
        }


@dataclass(slots=True)
class _Unit:
    field: str
    message_id: str | None
    part_id: str | None
    role: str | None
    text: str


@dataclass(slots=True)
class Scanner:
    settings: Settings
    agent: AgentClient
    cache: RuleCache
    state: DailyState
    manage: ManageClient
    lock: threading.Lock = field(default_factory=threading.Lock)

    # ------------------------------------------------------------------ #
    def run_once(
        self,
        *,
        start_ms: int,
        end_ms: int,
        force: bool = False,
        dry_run: bool = False,
        kind: str = "scheduled",
        ignore_dedup: bool = False,
        write_dedup: bool = True,
        run_id: int | None = None,
    ) -> RunStats:
        if not self.lock.acquire(blocking=False):
            logger.info("已有采集任务在执行，跳过本次 %s 请求", kind)
            raise ScanInProgress("scan in progress")
        started = time.monotonic()
        stats = RunStats(window_start_ms=start_ms, window_end_ms=end_ms)
        seq_text = f"#{run_id}" if run_id is not None else "-"
        logger.info(
            "采集开始: scanSeq=%s kind=%s 窗口=%s ~ %s force=%s dryRun=%s ignoreDedup=%s",
            seq_text,
            kind,
            fmt_time(start_ms),
            fmt_time(end_ms),
            force,
            dry_run,
            ignore_dedup,
        )
        # 参数说明逐行单独记录，避免多行日志被日志系统拆开、重排或重复拼接。
        for line in describe_run_params(kind, force, dry_run, ignore_dedup):
            logger.info("  %s", line)
        try:
            if kind in ("scheduled", "requested"):
                self.state.cleanup()

            sessions, _ = self.agent.list_sessions_paged(
                since_ms=start_ms, end_ms=end_ms, page_size=100
            )
            stats.listed = len(sessions)
            logger.info("会话列表拉取完成: 窗口内 %d 个会话", stats.listed)

            status_map, _ = self.agent.session_status()
            records = {} if ignore_dedup else self.state.load()
            logger.info(
                "运行状态与去重文件加载完成: 非 idle 状态 %d 个，去重记录 %d 个",
                len(status_map),
                len(records),
            )

            pending: list[tuple[str, int, Mapping[str, Any]]] = []
            for item in sessions:
                session_id = str(item.get("id") or "")
                if not session_id:
                    continue
                time_info = item.get("time") if isinstance(item.get("time"), Mapping) else {}
                updated = int(time_info.get("updated") or item.get("updated") or 0)
                status = status_map.get(session_id)
                if status and str(status.get("type") or "") in ("busy", "retry"):
                    stats.skipped_busy += 1
                    continue
                if not ignore_dedup and not self.state.should_scan(
                    {"id": session_id, "updated": updated}, records, force=force
                ):
                    stats.skipped_dedup += 1
                    continue
                pending.append((session_id, updated, item))

            logger.info(
                "会话筛选完成: 待采集 %d 个，跳过 busy/retry %d 个，跳过重复 %d 个",
                len(pending),
                stats.skipped_busy,
                stats.skipped_dedup,
            )

            archives: dict[str, dict[str, Any]] = {}
            if pending:
                logger.info(
                    "开始导出会话: %d 个，并发 %d", len(pending), self.settings.export_concurrency
                )
                with ThreadPoolExecutor(max_workers=self.settings.export_concurrency) as pool:
                    futures = {
                        pool.submit(self.agent.export_session, session_id): (session_id, updated)
                        for session_id, updated, _ in pending
                    }
                    for future in as_completed(futures):
                        session_id, _ = futures[future]
                        try:
                            archive = future.result()
                            if isinstance(archive, dict) and isinstance(archive.get("messages"), list):
                                archives[session_id] = archive
                            else:
                                stats.skipped_busy += 1
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("导出会话 %s 失败，跳过: %s", session_id, exc)
                            stats.skipped_busy += 1
                logger.info(
                    "会话导出完成: 成功 %d 个，失败/跳过 %d 个",
                    len(archives),
                    stats.skipped_busy,
                )
            else:
                logger.info("无待导出会话，跳过导出阶段")

            rules = self.cache.snapshot()
            logger.info("规则匹配开始: 待分析会话 %d 个，规则 %d 条", len(archives), len(rules))
            collected_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            entries: list[tuple[str, int, dict[str, Any] | None]] = []
            for session_id, updated, _ in pending:
                archive = archives.get(session_id)
                if archive is None:
                    continue
                stats.scanned += 1
                hits = analyze(archive, rules, self.settings)
                row = to_row(archive.get("info"), hits, self.settings.sandbox_id, self.settings.user_id, collected_at)
                if row is None:
                    entries.append((session_id, updated, None))
                    continue
                stats.sessions_hit += 1
                stats.rules_hit += len(hits)
                entries.append((session_id, updated, row))

            logger.info(
                "规则匹配完成: 扫描 %d 个会话，命中 %d 个会话，命中 %d 条规则",
                stats.scanned,
                stats.sessions_hit,
                stats.rules_hit,
            )

            logger.info(
                "准备写库: %d 条结果（dryRun=%s，批大小 %d）",
                len(entries),
                dry_run,
                self.settings.store_batch_size,
            )
            for batch in chunks(entries, self.settings.store_batch_size):
                rows = [row for _, _, row in batch if row is not None]
                if dry_run:
                    continue
                if rows:
                    logger.info("提交写库批次: %d 行", len(rows))
                    try:
                        result = self.manage.store_collections(
                            sandbox_id=self.settings.sandbox_id,
                            user_id=self.settings.user_id,
                            rows=rows,
                        )
                        stats.inserted += int(result.get("inserted") or 0)
                        stats.updated += int(result.get("updated") or 0)
                        stats.failed += int(result.get("failed") or 0)
                        logger.info(
                            "写库批次完成: inserted=%d updated=%d failed=%d",
                            stats.inserted,
                            stats.updated,
                            stats.failed,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("批量写库失败（%d 行）: %s", len(rows), exc)
                        stats.failed += len(rows)
                        continue
                if write_dedup:
                    self.state.mark([(session_id, updated) for session_id, updated, _ in batch])
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "采集结束: scanSeq=%s kind=%s %s",
                seq_text,
                kind,
                json.dumps(stats.to_json(), ensure_ascii=False),
            )
            return stats
        except Exception:
            logger.exception(
                "采集异常终止: scanSeq=%s kind=%s 窗口=%s ~ %s",
                seq_text,
                kind,
                fmt_time(start_ms),
                fmt_time(end_ms),
            )
            raise
        finally:
            self.lock.release()

    # ------------------------------------------------------------------ #
    def run_session(self, session_id: str) -> dict[str, Any]:
        if not self.lock.acquire(blocking=False):
            logger.info("已有采集任务在执行，跳过本次 session 扫描")
            raise ScanInProgress("scan in progress")
        started = time.monotonic()
        try:
            archive = self.agent.export_session(session_id)
            if not isinstance(archive, dict) or not isinstance(archive.get("messages"), list):
                raise RuntimeError(f"会话 {session_id} 导出结果非法")
            coords = tool_messages(archive)
            collected_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            row = session_row(archive, coords, collected_at, session_id)
            result: dict[str, Any] = {
                "sessionId": session_id,
                "messages": len(coords),
                "inserted": 0,
                "updated": 0,
                "failed": 0,
                "collectionId": "",
                "durationMs": 0,
            }
            if row is None:
                result["durationMs"] = int((time.monotonic() - started) * 1000)
                logger.info("会话扫描无成功工具调用: session=%s", session_id)
                return result
            stored = self.manage.store_collections(
                sandbox_id=self.settings.sandbox_id,
                user_id=self.settings.user_id,
                rows=[row],
            )
            ids = stored.get("ids") if isinstance(stored.get("ids"), list) else []
            result["inserted"] = int(stored.get("inserted") or 0)
            result["updated"] = int(stored.get("updated") or 0)
            result["failed"] = int(stored.get("failed") or 0)
            result["collectionId"] = str(ids[0]) if ids else ""
            result["durationMs"] = int((time.monotonic() - started) * 1000)
            logger.info("会话扫描完成: session=%s messages=%d collection=%s", session_id, result["messages"], result["collectionId"])
            return result
        except Exception:
            logger.exception("会话扫描异常终止: session=%s", session_id)
            raise
        finally:
            self.lock.release()

    # ------------------------------------------------------------------ #
    def run_scheduled(
        self,
        *,
        last_end_ms: int | None,
        now_ms: int | None = None,
        force: bool = False,
        kind: str = "scheduled",
        run_id: int | None = None,
    ) -> RunStats:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        fallback = now - self.settings.lookback_hours * 3600 * 1000
        start = fallback if last_end_ms is None else max(last_end_ms - self.settings.overlap_seconds * 1000, fallback)
        return self.run_once(start_ms=start, end_ms=now, kind=kind, force=force, run_id=run_id)


# ---------------------------------------------------------------------- #
# 采集参数说明（日志可读性）
# ---------------------------------------------------------------------- #
def describe_run_params(kind: str, force: bool, dry_run: bool, ignore_dedup: bool) -> list[str]:
    """把 kind / 窗口 / 三个开关的含义逐项拆成单行，逐条记录，避免多行日志被拆开重排。"""
    kind_text = {
        "scheduled": "定时扫描（按生效间隔触发）",
        "requested": "立即执行（manage 下发令牌触发）",
        "manual": "手动扫描（POST /api/v1/scan）",
        "backfill": "补采（POST /api/v1/backfill，按指定时间区间）",
    }.get(kind, f"未知类型 {kind}")
    force_text = (
        "强制：忽略去重文件重新采集，但仍会写回去重文件"
        if force
        else "否：已采集过的会话按去重文件跳过"
    )
    dry_text = "是：只做规则匹配，不写数据库（验证规则用）" if dry_run else "否：匹配后实际写库"
    dedup_text = (
        "是：忽略去重文件且补采结果不写回去重（可重复补同一批会话）"
        if ignore_dedup
        else "否：按去重文件过滤，采集后写回去重文件"
    )
    lines = [
        "参数说明:",
        f"- kind={kind}：{kind_text}",
    ]
    if kind in ("scheduled", "requested"):
        lines.extend(
            [
                "- 命中条件：规则需 enabled=1、deleted=0、配置了沙箱集合且包含当前 sandboxId，且 scheduleIerval>0（秒）",
                "- 间隔取值：多条命中取最小值；无命中用 SCAN_INTERVAL_SECONDS（默认 3600）；最终下限 60 秒",
                "- 触发节奏：首次=启动时刻+间隔，之后=上次扫描结束时刻+间隔，每 1 秒逼近；规则加载改写间隔时立即采集一次",
                "- 举例：规则A(sandboxIds=[sb-1,sb-3], 60s) 与规则B(sandboxIds=[sb-2], 120s)，当前 sb-1 → 取 60s；两条都不命中 sb-1 → 用默认 3600s",
            ]
        )
    lines.extend(
        [
            "- 窗口：按会话 time.updated 过滤，区间 = [max(上次结束-重叠秒数(默认300s), 当前-回溯小时(默认24h)), 当前]，非创建时间",
            f"- force={force}：{force_text}",
            f"- dryRun={dry_run}：{dry_text}",
            f"- ignoreDedup={ignore_dedup}：{dedup_text}",
        ]
    )
    return lines


# ---------------------------------------------------------------------- #
# 解析与匹配
# ---------------------------------------------------------------------- #
def fmt_time(ms: int) -> str:
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        # 测试或异常数据可能给出超出平台时间范围的值，日志里的原始毫秒数更可靠
        return str(ms)


def parse_time(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} 不是合法时间")
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 不能为空")
    text = value.strip()
    if text.isdigit():
        return int(text)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"{field} 时间格式非法: {value}")


def time_window(start_value: Any, end_value: Any, max_hours: int) -> tuple[int, int]:
    start = parse_time(start_value, "startTime")
    end = parse_time(end_value, "endTime")
    if end < start:
        raise ValueError("endTime 不能早于 startTime")
    if end - start > max_hours * 3600 * 1000:
        raise BackfillRangeError(f"补采跨度超过 {max_hours} 小时")
    return start, end


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def collect_units(archive: Mapping[str, Any], settings: Settings) -> list[_Unit]:
    info = archive.get("info") if isinstance(archive.get("info"), Mapping) else {}
    messages = archive.get("messages")
    messages = [item for item in messages if isinstance(item, Mapping)] if isinstance(messages, list) else []

    buckets: dict[str, list[_Unit]] = {
        "info.title": [],
        "message.error": [],
        "part.text": [],
        "tool.output": [],
        "tool.error": [],
        "part.reasoning": [],
        "user.text": [],
    }
    title = info.get("title")
    if isinstance(title, str) and title:
        buckets["info.title"].append(_Unit("info.title", None, None, None, title))

    for raw in messages:
        message_info = raw.get("info") if isinstance(raw.get("info"), Mapping) else raw
        message_id = str(message_info.get("id") or "") or None
        role = str(message_info.get("role") or "") or None
        error = message_info.get("error")
        if error:
            buckets["message.error"].append(
                _Unit("message.error", message_id, None, role, _as_text(error))
            )
        parts = raw.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            part_id = str(part.get("id") or "") or None
            part_message_id = str(part.get("messageID") or "") or message_id
            part_type = str(part.get("type") or "")
            if part_type == "tool":
                state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
                buckets["tool.output"].append(
                    _Unit("tool.output", part_message_id, part_id, role, _as_text(state.get("output")))
                )
                buckets["tool.error"].append(
                    _Unit("tool.error", part_message_id, part_id, role, _as_text(state.get("error")))
                )
            elif part_type == "reasoning":
                if settings.scan_reasoning:
                    buckets["part.reasoning"].append(
                        _Unit("part.reasoning", part_message_id, part_id, role, _as_text(part.get("text")))
                    )
            elif part_type == "text":
                if part.get("synthetic"):
                    continue
                unit = _Unit("part.text", part_message_id, part_id, role, _as_text(part.get("text")))
                if role == "user":
                    if settings.scan_user_text:
                        buckets["user.text"].append(unit)
                else:
                    buckets["part.text"].append(unit)

    order = ["info.title", "message.error", "part.text", "tool.output", "tool.error", "part.reasoning", "user.text"]
    return [unit for key in order for unit in buckets[key] if unit.text]


def make_coord(unit: _Unit, match: re.Match[str], text: str) -> dict[str, Any]:
    start, end = match.start(), match.end()
    newline = text.rfind("\n", 0, start)
    return {
        "field": unit.field,
        "messageId": unit.message_id,
        "partId": unit.part_id,
        "role": unit.role,
        "start": start,
        "end": end,
        "line": text.count("\n", 0, start) + 1,
        "column": start - newline,
        "match": match.group(0)[:200],
    }


def analyze(archive: Mapping[str, Any], rules: Sequence[Rule], settings: Settings) -> list[RuleHit]:
    units = collect_units(archive, settings)
    hits: list[RuleHit] = []
    for rule in rules:
        coords: list[dict[str, Any]] = []
        for unit in units:
            text = unit.text[: settings.text_scan_limit]
            for match in islice(rule.regex.finditer(text), settings.max_coords_per_rule + 1):
                coords.append(make_coord(unit, match, text))
                if len(coords) >= settings.max_coords_per_rule:
                    break
            if len(coords) >= settings.max_coords_per_rule:
                break
        if coords:
            hits.append(RuleHit(rule_id=rule.id, rule_name=rule.name, coords=coords))
    return hits


def to_row(
    info: Any,
    hits: Sequence[RuleHit],
    sandbox_id: str,
    user_id: str,
    collected_at: str,
) -> dict[str, Any] | None:
    if not hits or not isinstance(info, Mapping):
        return None
    return {
        "sessionId": str(info.get("id") or ""),
        "sessionTitle": str(info.get("title") or ""),
        "ruleIds": [hit.rule_id for hit in hits],
        "ruleNames": [hit.rule_name for hit in hits],
        "matchCoords": [{"ruleId": hit.rule_id, "coords": hit.coords} for hit in hits],
        "collectedAt": collected_at,
    }


SCAN_LIMIT = 100
SCAN_RULE = "session-tools"
SCAN_NAME = "会话工具回放"


def _info(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    info = raw.get("info") if isinstance(raw.get("info"), Mapping) else raw
    return info if isinstance(info, Mapping) else {}


def _parts(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    parts = raw.get("parts")
    return [item for item in parts if isinstance(item, Mapping)] if isinstance(parts, list) else []


def tool_status(part: Mapping[str, Any]) -> str:
    state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
    return str(state.get("status") or "")


def tool_ok(parts: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    tools = [part for part in parts if str(part.get("type") or "") == "tool"]
    if not tools:
        return []
    for part in tools:
        status = tool_status(part)
        if status != "completed":
            return []
        state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
        if state.get("error"):
            return []
    return list(tools)


def shot_of(parts: Sequence[Mapping[str, Any]]) -> str | None:
    for part in parts:
        if str(part.get("type") or "") != "step-start":
            continue
        shot = part.get("snapshot")
        if isinstance(shot, str) and shot.strip():
            return shot
    return None


def tool_messages(
    archive: Mapping[str, Any],
    limit: int = SCAN_LIMIT,
) -> list[dict[str, Any]]:
    messages = archive.get("messages")
    rows = [item for item in messages if isinstance(item, Mapping)] if isinstance(messages, list) else []
    info = archive.get("info") if isinstance(archive.get("info"), Mapping) else {}
    folder = str(info.get("directory") or "").strip() or None
    out: list[dict[str, Any]] = []
    cap = max(1, int(limit))
    for raw in rows:
        msg = _info(raw)
        if str(msg.get("role") or "") != "assistant":
            continue
        mid = str(msg.get("id") or "").strip()
        if not mid:
            continue
        parts = _parts(raw)
        tools = tool_ok(parts)
        if not tools:
            continue
        shot = shot_of(parts)
        first = tools[0]
        pid = str(first.get("id") or "").strip() or None
        out.append(
            {
                "field": "tool.output",
                "messageId": mid,
                "partId": pid,
                "role": "assistant",
                "snapshot": shot,
                "directory": folder,
                "start": 0,
                "end": 0,
                "line": 1,
                "column": 1,
            }
        )
        if len(out) >= cap:
            break
    return out


def session_row(
    archive: Mapping[str, Any],
    coords: Sequence[Mapping[str, Any]],
    collected_at: str,
    session_id: str = "",
) -> dict[str, Any] | None:
    info = archive.get("info") if isinstance(archive.get("info"), Mapping) else {}
    sid = str((info or {}).get("id") or session_id)
    if not sid or not coords:
        return None
    folder = str((info or {}).get("directory") or "").strip() or None
    return {
        "sessionId": sid,
        "sessionTitle": str((info or {}).get("title") or ""),
        "directory": folder,
        "ruleIds": [SCAN_RULE],
        "ruleNames": [SCAN_NAME],
        "matchCoords": [{"ruleId": SCAN_RULE, "coords": list(coords)}],
        "status": "active",
        "collectedAt": collected_at,
    }


def chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), max(1, size)):
        yield items[start : start + max(1, size)]

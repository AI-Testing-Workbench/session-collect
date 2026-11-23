"""对外数据结构与内部判定结果的模型。

字段命名约定：
* 内部计算全部用 snake_case；
* 回调/HTTP 响应统一用 camelCase（与 testagent 的 Session.Info / MessageV2 风格一致），
  转换集中在各模型的 ``to_dict()`` 里，避免框架层再做别名魔法。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

MatchType = Literal["abnormal", "completed", "tool_error_rate"]
"""命中的条件类型：异常数据 / 正常执行完成的数据 / 工具错误率超阈值。"""

SessionStatus = Literal["completed", "aborted", "failed", "unfinished", "empty"]
"""session 执行结果：正常完成 / 用户中断 / 执行失败 / 未结束 / 无有效消息。"""


@dataclass(slots=True)
class PatternHit:
    """一条正则命中记录。"""

    rule: str
    category: Literal["abnormal", "success"]
    severity: Literal["error", "warning", "info"]
    field: str
    snippet: str
    message_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "category": self.category,
            "severity": self.severity,
            "field": self.field,
            "snippet": self.snippet,
            "messageId": self.message_id,
        }


@dataclass(slots=True)
class ToolCallStat:
    """按工具名聚合的调用/失败次数。"""

    tool: str
    calls: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "calls": self.calls, "errors": self.errors}


@dataclass(slots=True)
class SessionAnalysis:
    """单个 session 的分析结果。"""

    session_id: str
    sandbox_id: str
    title: str | None = None
    parent_id: str | None = None
    directory: str | None = None
    agent: str | None = None
    model: str | None = None
    created_at: int | None = None
    updated_at: int | None = None
    duration_ms: int | None = None

    status: SessionStatus = "empty"
    user_messages: int = 0
    assistant_messages: int = 0

    tool_calls: int = 0
    tool_errors: int = 0
    tool_error_rate: float = 0.0
    tool_stats: list[ToolCallStat] = field(default_factory=list)

    error_count: int = 0
    error_names: list[str] = field(default_factory=list)
    retry_count: int = 0
    abnormal_signals: list[str] = field(default_factory=list)

    abnormal_hits: list[PatternHit] = field(default_factory=list)
    success_hits: list[PatternHit] = field(default_factory=list)

    match_types: list[MatchType] = field(default_factory=list)
    analyzed_at: int = field(default_factory=lambda: int(time.time() * 1000))

    # ------------------------------------------------------------------ #
    @property
    def signature(self) -> str:
        """用于去重：同一 session 内容未变则签名一致。"""

        return "|".join(
            [
                str(self.updated_at or 0),
                self.status,
                str(self.tool_calls),
                str(self.tool_errors),
                str(self.error_count),
                ",".join(sorted(self.match_types)),
            ]
        )

    @property
    def matched(self) -> bool:
        return bool(self.match_types)

    def summary_text(self) -> str:
        return (
            f"session={self.session_id} status={self.status} "
            f"tools={self.tool_calls}/{self.tool_errors}({self.tool_error_rate:.2%}) "
            f"errors={self.error_count} matches={','.join(self.match_types) or '-'}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "sandboxId": self.sandbox_id,
            "title": self.title,
            "parentId": self.parent_id,
            "directory": self.directory,
            "agent": self.agent,
            "model": self.model,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "durationMs": self.duration_ms,
            "status": self.status,
            "userMessages": self.user_messages,
            "assistantMessages": self.assistant_messages,
            "toolCalls": self.tool_calls,
            "toolErrors": self.tool_errors,
            "toolErrorRate": round(self.tool_error_rate, 6),
            "toolStats": [item.to_dict() for item in self.tool_stats],
            "errorCount": self.error_count,
            "errorNames": self.error_names,
            "retryCount": self.retry_count,
            "abnormalSignals": self.abnormal_signals,
            "abnormalHits": [hit.to_dict() for hit in self.abnormal_hits],
            "successHits": [hit.to_dict() for hit in self.success_hits],
            "matchTypes": list(self.match_types),
        }


@dataclass(slots=True)
class SendResult:
    """回调上报结果。"""

    ok: bool
    skipped: bool = False
    dry_run: bool = False
    status_code: int | None = None
    attempts: int = 0
    error: str | None = None
    response_body: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "skipped": self.skipped,
            "dryRun": self.dry_run,
            "statusCode": self.status_code,
            "attempts": self.attempts,
            "error": self.error,
            "responseBody": self.response_body,
        }


@dataclass(slots=True)
class ScanResult:
    """一次扫描的完整结果，同时作为 ``POST /api/v1/scan`` 的响应体。"""

    scan_id: str
    trigger: str
    started_at: int
    finished_at: int | None = None
    window_start: int | None = None
    window_end: int | None = None

    sessions_listed: int = 0
    sessions_analyzed: int = 0
    sessions_skipped_busy: int = 0
    fetch_errors: int = 0
    analyze_errors: int = 0

    matched: list[SessionAnalysis] = field(default_factory=list)
    reported: list[SessionAnalysis] = field(default_factory=list)
    report: SendResult | None = None
    storage: SendResult | None = None
    rules_source: str | None = None
    rules_count: int | None = None
    payload: dict[str, Any] | None = None
    error: str | None = None

    @property
    def duration_ms(self) -> int | None:
        if self.finished_at is None:
            return None
        return self.finished_at - self.started_at

    def to_dict(self, *, include_sessions: bool = True) -> dict[str, Any]:
        match_counts: dict[str, int] = {}
        for item in self.matched:
            for match in item.match_types:
                match_counts[match] = match_counts.get(match, 0) + 1
        data: dict[str, Any] = {
            "scanId": self.scan_id,
            "trigger": self.trigger,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "durationMs": self.duration_ms,
            "windowStart": self.window_start,
            "windowEnd": self.window_end,
            "sessionsListed": self.sessions_listed,
            "sessionsAnalyzed": self.sessions_analyzed,
            "sessionsSkippedBusy": self.sessions_skipped_busy,
            "fetchErrors": self.fetch_errors,
            "analyzeErrors": self.analyze_errors,
            "matchedCount": len(self.matched),
            "reportedCount": len(self.reported),
            "matchTypeCounts": match_counts,
            "report": self.report.to_dict() if self.report else None,
            "storage": self.storage.to_dict() if self.storage else None,
            "rulesSource": self.rules_source,
            "rulesCount": self.rules_count,
            "error": self.error,
        }
        if include_sessions:
            data["matched"] = [item.to_dict() for item in self.matched]
            data["reported"] = [item.to_dict() for item in self.reported]
        else:
            data["matchedSessionIds"] = [item.session_id for item in self.matched]
            data["reportedSessionIds"] = [item.session_id for item in self.reported]
        return data

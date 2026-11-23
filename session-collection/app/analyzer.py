"""session 分析器：把 agent 导出的 session 归档转换成结构化判定结果。

判定依据（与需求一一对应）：

1. **异常数据**
   * assistant 消息带 ``error``（含 ``MessageAbortedError`` 中断）
   * 出现 LLM 重试（``retry`` part）、工具调用异常（``invalid`` 工具、pending/running 残留）
   * 正则规则在 assistant 文本 / 工具输出里命中异常特征（Traceback、exit code 1、timeout…）
   * 消息流没有正常收尾（最后一条 assistant 消息没有 ``time.completed``）

2. **正常执行完成的数据**
   * 最后一条 assistant 消息已 ``time.completed``，且
   * 没有任何 assistant 错误 / 工具失败 / 异常正则命中

3. **工具错误率 ≥ 阈值（默认 5%）**
   * 工具失败次数 / 工具调用总次数 ≥ ``TOOL_ERROR_RATE_THRESHOLD``
   * 且工具调用次数 ≥ ``MIN_TOOL_CALLS``（避免 1 次调用 1 次失败被放大）
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Mapping

from .models import SessionAnalysis, ToolCallStat
from .patterns import ABNORMAL_RULES, SUCCESS_RULES, PatternRule, scan_text

# 视为"执行失败"的 step-finish 原因
_FAILED_FINISH_REASONS = {"error", "content-filter", "content_filter"}


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return None
    return None


def _message_info(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping) and isinstance(raw.get("info"), Mapping):
        return raw["info"]  # type: ignore[return-value]
    return raw if isinstance(raw, Mapping) else {}


def _message_parts(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, Mapping):
        parts = raw.get("parts")
        if isinstance(parts, list):
            return [part for part in parts if isinstance(part, Mapping)]
    return []


def _error_name(error: Any) -> str | None:
    if isinstance(error, Mapping):
        name = error.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def _error_text(error: Any) -> str:
    if isinstance(error, Mapping):
        data = error.get("data")
        if isinstance(data, Mapping):
            message = data.get("message")
            if isinstance(message, str):
                return message
            body = data.get("responseBody")
            if isinstance(body, str):
                return body
        message = error.get("message")
        if isinstance(message, str):
            return message
    if isinstance(error, str):
        return error
    return ""


def analyze_session(
    archive: Mapping[str, Any],
    *,
    sandbox_id: str,
    tool_error_rate_threshold: float = 0.05,
    min_tool_calls: int = 1,
    text_scan_limit: int = 20_000,
    abnormal_rules: tuple[PatternRule, ...] | None = None,
    success_rules: tuple[PatternRule, ...] | None = None,
) -> SessionAnalysis:
    """分析单个 session 归档。

    ``archive`` 结构同 ``GET /session/{sessionID}/export``：
    ``{"info": {...Session.Info}, "messages": [{"info": {...}, "parts": [...]}]}``。
    ``abnormal_rules`` / ``success_rules`` 不传时使用内置规则集；传入时**替换**
    对应类别的规则（来自 session-manager 的动态规则）。
    """

    abnormal_rule_set = abnormal_rules if abnormal_rules is not None else ABNORMAL_RULES
    success_rule_set = success_rules if success_rules is not None else SUCCESS_RULES

    info = archive.get("info") if isinstance(archive.get("info"), Mapping) else {}
    info = info or {}  # type: ignore[assignment]
    messages = archive.get("messages")
    if not isinstance(messages, list):
        messages = []

    time_info = info.get("time") if isinstance(info.get("time"), Mapping) else {}
    time_info = time_info or {}
    created_at = _as_int(time_info.get("created"))
    updated_at = _as_int(time_info.get("updated"))

    model_info = info.get("model") if isinstance(info.get("model"), Mapping) else {}
    model_label = None
    if model_info:
        model_label = f"{model_info.get('providerID', '?')}/{model_info.get('id', '?')}"

    analysis = SessionAnalysis(
        session_id=str(info.get("id") or archive.get("sessionID") or ""),
        sandbox_id=sandbox_id,
        title=info.get("title") if isinstance(info.get("title"), str) else None,
        parent_id=info.get("parentID") if isinstance(info.get("parentID"), str) else None,
        directory=info.get("directory") if isinstance(info.get("directory"), str) else None,
        agent=info.get("agent") if isinstance(info.get("agent"), str) else None,
        model=model_label,
        created_at=created_at,
        updated_at=updated_at,
    )

    tool_stats: "OrderedDict[str, ToolCallStat]" = OrderedDict()
    signals: list[str] = []
    aborted = False
    assistant_all_completed = True
    running_tools = 0
    last_assistant_completed: bool | None = None

    for raw in messages:
        message = _message_info(raw)
        role = message.get("role")

        if role == "user":
            analysis.user_messages += 1
            continue
        if role != "assistant":
            continue

        analysis.assistant_messages += 1

        error = message.get("error")
        if error:
            analysis.error_count += 1
            name = _error_name(error) or "UnknownError"
            if name not in analysis.error_names:
                analysis.error_names.append(name)
            if name == "MessageAbortedError":
                aborted = True
                signals.append("user_abort")
            else:
                signals.append(f"assistant_error:{name}")
                # 错误正文本身也可能带异常特征，做一次正则补充
                hits = scan_text(
                    _error_text(error),
                    rules=abnormal_rule_set,
                    field="assistant_error",
                    message_id=message.get("id") if isinstance(message.get("id"), str) else None,
                    max_chars=text_scan_limit,
                )
                analysis.abnormal_hits.extend(hits)

        message_time = message.get("time") if isinstance(message.get("time"), Mapping) else {}
        completed = _as_int((message_time or {}).get("completed"))
        last_assistant_completed = completed is not None
        if completed is None:
            assistant_all_completed = False

        for part in _message_parts(raw):
            part_type = part.get("type")
            message_id = part.get("messageID") if isinstance(part.get("messageID"), str) else None

            if part_type == "tool":
                tool_name = str(part.get("tool") or "unknown")
                state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
                state = state or {}
                state_status = state.get("status")
                analysis.tool_calls += 1
                stat = tool_stats.setdefault(tool_name, ToolCallStat(tool=tool_name))
                stat.calls += 1

                if state_status == "error":
                    analysis.tool_errors += 1
                    stat.errors += 1
                    signals.append(f"tool_error:{tool_name}")
                elif state_status in ("pending", "running"):
                    running_tools += 1
                    signals.append(f"tool_unfinished:{tool_name}")
                elif state_status == "completed":
                    analysis.abnormal_hits.extend(
                        scan_text(
                            state.get("output") if isinstance(state.get("output"), str) else None,
                            rules=abnormal_rule_set,
                            field="tool_output",
                            message_id=message_id,
                            max_chars=text_scan_limit,
                        )
                    )
                continue

            if part_type == "text":
                if part.get("synthetic"):
                    continue
                text = part.get("text") if isinstance(part.get("text"), str) else None
                analysis.abnormal_hits.extend(
                    scan_text(
                        text,
                        rules=abnormal_rule_set,
                        field="text",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                analysis.success_hits.extend(
                    scan_text(
                        text,
                        rules=success_rule_set,
                        field="text",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                continue

            if part_type == "retry":
                analysis.retry_count += 1
                name = _error_name(part.get("error")) or "unknown"
                signals.append(f"llm_retry:{name}")
                continue

            if part_type == "step-finish":
                reason = part.get("reason")
                if isinstance(reason, str) and reason.lower() in _FAILED_FINISH_REASONS:
                    signals.append(f"finish_reason:{reason}")

    analysis.tool_stats = list(tool_stats.values())
    analysis.tool_error_rate = (analysis.tool_errors / analysis.tool_calls) if analysis.tool_calls else 0.0

    # ---------------- 执行结果状态 ---------------- #
    if analysis.user_messages == 0 and analysis.assistant_messages == 0:
        status = "empty"
    elif aborted:
        status = "aborted"
    elif analysis.error_count > 0:
        status = "failed"
    elif analysis.assistant_messages == 0 or not assistant_all_completed or running_tools:
        status = "unfinished"
    else:
        status = "completed"
    analysis.status = status  # type: ignore[assignment]

    if status == "unfinished":
        signals.append("unfinished_generation")

    # ---------------- 三个条件的命中判定 ---------------- #
    abnormal = bool(analysis.error_count or analysis.retry_count or analysis.abnormal_hits)
    if status in ("aborted", "failed"):
        abnormal = True
    if status == "unfinished" and not running_tools:
        # 空闲但消息没写完：说明生成过程被打断（进程退出/崩溃）
        abnormal = True

    clean_completed = (
        status == "completed"
        and analysis.error_count == 0
        and analysis.tool_errors == 0
        and analysis.retry_count == 0
        and not analysis.abnormal_hits
    )

    rate_matched = (
        analysis.tool_calls >= max(1, min_tool_calls)
        and analysis.tool_error_rate >= tool_error_rate_threshold
    )

    match_types: list[str] = []
    if abnormal:
        match_types.append("abnormal")
    if clean_completed:
        match_types.append("completed")
    if rate_matched:
        match_types.append("tool_error_rate")

    analysis.match_types = match_types  # type: ignore[assignment]
    # 去重但保持顺序
    analysis.abnormal_signals = list(dict.fromkeys(signals))

    if created_at and updated_at and updated_at >= created_at:
        analysis.duration_ms = updated_at - created_at

    return analysis

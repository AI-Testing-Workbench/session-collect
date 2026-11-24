"""session 分析器：把 agent 导出的 session 归档转换成结构化判定结果。

判定原则（三类规则驱动，任一命中即采集）：

* **状态规则**（``state_rules``）—— 权威来源。会话的"正常完成 / 异常 / 用户中断"
  严格按 testagent-core / testagent-kilo 的 IdleReason 语义判定（见
  :mod:`session_state`），不依赖任何正则文本；命中写入 ``state_hits``；
* **正则规则**（``abnormal_rules`` / ``success_rules``）—— 用户可选的文本证据规则，
  对归档文本做匹配，命中写入 ``abnormal_hits`` / ``success_hits``；
* **数据规则**（``metric_rules``）—— 对结构化指标按固定数据规范做比较，指标口径
  与 kilo ``SessionEvaluationMetrics`` 一致，命中写入 ``metric_hits``；

三类命中共同决定 ``match_types``；一类都没命中就不会被采集。规则全部来自
session-manager 下发，本模块不内置任何判定规则。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Mapping

from .metric_rules import MetricRule, evaluate_metric_rules, match_type_for
from .models import SessionAnalysis, StateHit, ToolCallStat
from .patterns import PatternRule, scan_text
from .session_state import (
    ABNORMAL_FINISH_REASONS,
    StateRule,
    derive_state,
    match_state_rules,
    state_signals,
)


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
    text_scan_limit: int = 20_000,
    abnormal_rules: tuple[PatternRule, ...] = (),
    success_rules: tuple[PatternRule, ...] = (),
    metric_rules: tuple[MetricRule, ...] | list[MetricRule] = (),
    state_rules: tuple[StateRule, ...] | list[StateRule] = (),
) -> SessionAnalysis:
    """分析单个 session 归档，按状态规则 + 正则规则 + 数据规则决定是否命中。

    ``archive`` 结构同 ``GET /session/{sessionID}/export``：
    ``{"info": {...Session.Info}, "messages": [{"info": {...}, "parts": [...]}]}``。

    四类规则集全部由调用方从 session-manager 下发的规则解析后传入，默认空表示
    该类别不参与命中；本函数不内置任何规则。
    """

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
            signals.append(f"assistant_error:{name}")

            # 错误文本同样交给规则匹配（包括 user_abort，规则可以配置是否捕获它）
            analysis.abnormal_hits.extend(
                scan_text(
                    _error_text(error),
                    rules=abnormal_rules,
                    field="assistant_error",
                    message_id=message.get("id") if isinstance(message.get("id"), str) else None,
                    max_chars=text_scan_limit,
                )
            )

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
                    signals.append(f"tool_unfinished:{tool_name}")

                output = state.get("output") if isinstance(state.get("output"), str) else None
                analysis.abnormal_hits.extend(
                    scan_text(
                        output,
                        rules=abnormal_rules,
                        field="tool_output",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                analysis.success_hits.extend(
                    scan_text(
                        output,
                        rules=success_rules,
                        field="tool_output",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                error_text = state.get("error") if isinstance(state.get("error"), str) else None
                analysis.abnormal_hits.extend(
                    scan_text(
                        error_text,
                        rules=abnormal_rules,
                        field="tool_error",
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
                        rules=abnormal_rules,
                        field="text",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                analysis.success_hits.extend(
                    scan_text(
                        text,
                        rules=success_rules,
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
                analysis.abnormal_hits.extend(
                    scan_text(
                        _error_text(part.get("error")) or name,
                        rules=abnormal_rules,
                        field="retry_error",
                        message_id=message_id,
                        max_chars=text_scan_limit,
                    )
                )
                continue

            if part_type == "step-finish":
                reason = part.get("reason")
                # core processor.ts:551/571：异常 finishReason 已在 session_state 判定，
                # 这里只保留诊断信号（用同一份常量，避免两处语义漂移）
                if isinstance(reason, str) and reason.lower() in ABNORMAL_FINISH_REASONS:
                    signals.append(f"finish_reason:{reason}")

    analysis.tool_stats = list(tool_stats.values())
    analysis.tool_error_rate = (analysis.tool_errors / analysis.tool_calls) if analysis.tool_calls else 0.0

    # ---------------- 状态判定：core/kilo 语义（权威，非正则） ---------------- #
    evidence = derive_state(archive)
    analysis.state = evidence.state
    analysis.abnormal_signals = list(dict.fromkeys([*analysis.abnormal_signals, *state_signals(evidence)]))

    # ---------------- 命中判定：三类规则，任一命中即采集 ---------------- #
    match_types: list[Any] = []

    # 1) 状态规则：会话终结状态等于规则声明的 IdleReason 即命中
    matched_rule_names = match_state_rules(evidence, state_rules)
    rule_by_name_map = {rule.name: rule for rule in state_rules}
    for rule_name in matched_rule_names:
        rule = rule_by_name_map[rule_name]
        analysis.state_hits.append(
            StateHit(rule=rule.name, state=rule.state, severity=rule.severity)
        )
    if analysis.state_hits:
        match_types.append("session_state")

    # 2) 正则规则：文本证据，命中即采集
    if analysis.abnormal_hits:
        match_types.append("abnormal")
    if analysis.success_hits:
        match_types.append("completed")

    # 3) 数据规则：对已解析出的结构化指标按固定数据规范比较
    analysis.metric_hits = evaluate_metric_rules(analysis, metric_rules)
    for hit in analysis.metric_hits:
        label = match_type_for(hit.metric)
        if label not in match_types:
            match_types.append(label)

    analysis.match_types = match_types  # type: ignore[assignment]
    # 去重但保持顺序（这些信号只用于诊断，不影响是否采集）
    analysis.abnormal_signals = list(dict.fromkeys([*signals, *analysis.abnormal_signals]))

    if created_at and updated_at and updated_at >= created_at:
        analysis.duration_ms = updated_at - created_at

    return analysis

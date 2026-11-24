"""会话终结状态判定：语义严格对齐 testagent-core 与 testagent-kilo。

这是"正常执行完成 / 异常数据"的权威判定来源，**不依赖任何正则文本匹配**。
状态取自两个项目导出归档里的结构化字段，依据如下：

* core ``packages/opencode/src/session/status.ts:10``::

      IdleReason = "completed" | "user_abort" | "error"

* core ``packages/opencode/src/session/run-state.ts:66``：会话正常跑完，
  ``onIdle`` 未设置 reason 时默认 ``"completed"``。
* core ``packages/opencode/src/session/processor.ts:871``：出错收尾时
  ``AbortedError.isInstance(error) ? "user_abort" : "error"``；
  ``AbortedError`` 的名字就是 ``MessageAbortedError``（message-v2.ts:45）。
* core ``packages/opencode/src/session/message-v2.ts:455-465``：assistant error
  合法取值为 AuthError / UnknownError / OutputLengthError / MessageAbortedError /
  StructuredOutputError / ContextOverflowError / APIError。
* core ``message-v2.ts:291-348``：tool state 为
  ``pending | running | completed | error``；失败即 ``status == "error"``。
* kilo ``packages/sdk/js/src/v2/gen/types.gen.ts``：SessionStatus 与 core 同构；
  ``SessionEvaluationMetrics.ts:227-228``：tool 错误数 =
  ``state.status === "error"`` 的 tool part 数；分母 = 全部 tool part 数。

归档（``/session/{id}/export``）里没有持久化的 ``status`` 字段（idle 会话会被
从 status map 删除，status.ts:92-96），因此这里从 assistant 消息、part 结构
**重建**出等价的 IdleReason 语义。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, Mapping

logger = logging.getLogger(__name__)

# 与 core status.ts:10 的 IdleReason 完全一致；额外保留 unfinished 表示"还没 idle"。
SessionState = Literal["completed", "user_abort", "error", "unfinished", "empty"]
SESSION_STATES: tuple[str, ...] = ("completed", "user_abort", "error", "unfinished", "empty")

# core message-v2.ts:45 —— AbortedError 的 name 就是 MessageAbortedError。
ABORT_ERROR_NAMES = frozenset({"MessageAbortedError"})

# core message-v2.ts:455-465 + kilo types.gen.ts:70-120 的 assistant error 枚举。
# 只要 error.name 命中这些之一就是 core 语义里的 "error"（除 MessageAbortedError）。
KNOWN_ERROR_NAMES = frozenset(
    {
        "ProviderAuthError",
        "AuthError",
        "UnknownError",
        "OutputLengthError",
        "MessageOutputLengthError",
        "MessageAbortedError",
        "StructuredOutputError",
        "ContextOverflowError",
        "APIError",
        "ApiError",
    }
)

# core processor.ts:551、571-620：finishReason=length/stop + invalid 工具，
# 或文本以非结束符收尾且无工具调用，都会被 core 记为模型侧输出异常。
ABNORMAL_FINISH_REASONS = frozenset(
    {"error", "content-filter", "content_filter", "length", "cancelled", "cancel"}
)


@dataclass(slots=True)
class StateEvidence:
    """推导出的 core/kilo 语义状态 + 可追溯的证据。"""

    state: SessionState
    error_name: str | None = None
    assistant_completed: bool = True
    pending_tools: int = 0
    failed_tools: int = 0
    finish_reason: str | None = None
    abnormal_finish: bool = False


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


def derive_state(archive: Mapping[str, Any]) -> StateEvidence:
    """从会话导出归档重建 core/kilo 语义的终结状态与证据。

    判定顺序严格对齐 core：先 assistant error（AbortedError → user_abort，
    其它 → error），再工具/收尾是否完毕（unfinished），最后默认 completed。
    """

    messages = archive.get("messages")
    if not isinstance(messages, list):
        messages = []

    assistant_count = 0
    all_completed = True
    pending_tools = 0
    failed_tools = 0
    first_error_name: str | None = None
    last_finish_reason: str | None = None
    abnormal_finish = False

    for raw in messages:
        if not isinstance(raw, Mapping):
            continue
        info = raw.get("info") if isinstance(raw.get("info"), Mapping) else raw
        info = info or {}
        if info.get("role") != "assistant":
            continue
        assistant_count += 1

        # 1) assistant error —— core processor.ts:866/871 的判定入口
        error = info.get("error")
        if isinstance(error, Mapping) and first_error_name is None:
            name = error.get("name")
            if isinstance(name, str) and name:
                first_error_name = name

        # 2) time.completed —— core message-v2.ts:545 可选字段，缺失即未收尾
        msg_time = info.get("time") if isinstance(info.get("time"), Mapping) else {}
        if _as_int((msg_time or {}).get("completed")) is None:
            all_completed = False

        parts = raw.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            part_type = part.get("type")
            if part_type == "tool":
                state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
                state = state or {}
                status = state.get("status")
                # core message-v2.ts:336-348 + kilo ToolErrorCounter.ts:5
                if status == "error":
                    failed_tools += 1
                elif status in ("pending", "running"):
                    pending_tools += 1
            elif part_type == "step-finish":
                reason = part.get("reason")
                if isinstance(reason, str) and reason:
                    last_finish_reason = reason
                    if reason.lower() in ABNORMAL_FINISH_REASONS:
                        abnormal_finish = True
            # core processor.ts:551：finishReason=stop/length 且存在 invalid 工具 → 异常
            elif part_type == "tool" and part.get("tool") == "invalid":
                abnormal_finish = True

    if assistant_count == 0:
        state = "empty"
    elif first_error_name in ABORT_ERROR_NAMES:
        # core AbortedError → user_abort（不算异常，回应最初"只是没做完"的诉求）
        state = "user_abort"
    elif first_error_name in KNOWN_ERROR_NAMES or (first_error_name is not None and not all_completed):
        # 其它已知 assistant error → error
        state = "error"
    elif pending_tools or not all_completed or abnormal_finish:
        # 还没 idle：工具在跑 / 消息无 completed / finishReason 异常
        state = "unfinished"
    else:
        # core run-state.ts:66：默认 completed
        state = "completed"

    return StateEvidence(
        state=state,  # type: ignore[arg-type]
        error_name=first_error_name,
        assistant_completed=all_completed,
        pending_tools=pending_tools,
        failed_tools=failed_tools,
        finish_reason=last_finish_reason,
        abnormal_finish=abnormal_finish,
    )


def state_signals(evidence: StateEvidence) -> list[str]:
    """把状态证据转成可诊断的信号列表（不参与命中判定）。"""

    signals: list[str] = []
    if evidence.state == "user_abort":
        # core 语义：user_abort 与 error 是两个独立 IdleReason，信号也要分开
        signals.append("user_abort")
    if evidence.error_name:
        signals.append(f"error:{evidence.error_name}")
    if evidence.pending_tools:
        signals.append(f"pending_tools:{evidence.pending_tools}")
    if evidence.failed_tools:
        signals.append(f"failed_tools:{evidence.failed_tools}")
    if evidence.abnormal_finish and evidence.finish_reason:
        signals.append(f"finish_reason:{evidence.finish_reason}")
    if not evidence.assistant_completed:
        signals.append("unfinished_generation")
    return signals


@dataclass(frozen=True, slots=True)
class StateRule:
    """一条状态采集规则：匹配 core/kilo 语义的终结状态。"""

    name: str
    state: str
    description: str = ""
    severity: Literal["error", "warning", "info"] = "error"


def parse_state_rule(name: str, state: str, *, description: str = "", severity: str = "error") -> StateRule | None:
    """解析状态规则；``state`` 必须是 IdleReason 之一。"""

    value = (state or "").strip().lower()
    if value not in SESSION_STATES:
        return None
    return StateRule(
        name=name,
        state=value,
        description=description,
        severity=severity if severity in ("error", "warning", "info") else "error",
    )


def match_state_rules(evidence: StateEvidence, rules: tuple[StateRule, ...] | list[StateRule]) -> list[str]:
    """返回命中的规则名列表（状态等于规则声明的 state 即命中）。"""

    return [rule.name for rule in rules if rule.state == evidence.state]

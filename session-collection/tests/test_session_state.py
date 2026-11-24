"""状态规则测试：正常/异常判定严格对齐 testagent-core / testagent-kilo 的 IdleReason。

不依赖任何正则文本：纯代码回答也算 completed；MessageAbortedError 是独立的
user_abort，不混入 error；工具错误率口径 = error tool 数 / 全部 tool 数。
"""

from __future__ import annotations

from app.analyzer import analyze_session
from app.metric_rules import parse_metric_rule
from app.session_state import (
    derive_state,
    match_state_rules,
    parse_state_rule,
)
from tests.fixtures import (
    assistant_message,
    make_archive,
    many_tool_parts,
    text_part,
    user_message,
)

COMPLETED_RULE = parse_state_rule("正常执行完成的数据", "completed")
ERROR_RULE = parse_state_rule("异常数据", "error")
ABORT_RULE = parse_state_rule("数据采集中断任务", "user_abort")
RULES = tuple(r for r in (COMPLETED_RULE, ERROR_RULE, ABORT_RULE) if r)


def _analyze(archive, **kwargs):
    return analyze_session(
        archive,
        sandbox_id="sbx-test",
        state_rules=RULES,
        abnormal_rules=(),
        success_rules=(),
        **kwargs,
    )


def test_plain_code_answer_is_completed_and_collected():
    """没有 BUILD SUCCESS / passed 文本，但 assistant 正常收尾 → completed → 采集。

    这正是用户反馈漏采的 ses_df4d56a7cffe（冒泡排序问答）场景。
    """

    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(parts=[text_part("```java\nclass BubbleSort {}\n```")]),
        ]
    )
    evidence = derive_state(archive)
    assert evidence.state == "completed"

    result = _analyze(archive)
    assert result.state == "completed"
    assert result.state == "completed"
    assert result.match_types == ["session_state"]
    assert [hit.state for hit in result.state_hits] == ["completed"]
    assert result.matched is True


def test_unfinished_assistant_is_not_completed():
    """assistant 无 time.completed → unfinished（还没 idle），不命中 completed/error。"""

    archive = make_archive(messages=[user_message(), assistant_message(completed=False)])
    evidence = derive_state(archive)
    assert evidence.state == "unfinished"

    result = _analyze(archive)
    assert result.state == "unfinished"
    assert result.match_types == []
    assert result.matched is False


def test_message_aborted_error_is_user_abort_not_error():
    """MessageAbortedError → user_abort（独立 IdleReason），不算异常、不混入 error。"""

    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(error={"name": "MessageAbortedError", "data": {"message": "aborted"}}),
        ]
    )
    evidence = derive_state(archive)
    assert evidence.state == "user_abort"

    result = _analyze(archive)
    assert result.state == "user_abort"
    assert result.state == "user_abort"
    assert "user_abort" in result.abnormal_signals
    # 三个规则里没有 error/completed 命中；若配置了 user_abort 规则才会采集
    assert [hit.state for hit in result.state_hits] == ["user_abort"]
    assert result.matched is True  # 因为 RULES 里配了 user_abort 采集规则


def test_user_abort_not_collected_when_no_abort_rule():
    """默认不配 user_abort 规则时，中断会话不会被采集（最初的核心诉求）。"""

    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(error={"name": "MessageAbortedError", "data": {"message": "aborted"}}),
        ]
    )
    result = analyze_session(
        archive,
        sandbox_id="sbx-test",
        state_rules=(COMPLETED_RULE, ERROR_RULE),
        abnormal_rules=(),
        success_rules=(),
    )
    assert result.state == "user_abort"
    assert result.match_types == []
    assert result.matched is False


def test_api_error_is_error_and_collected():
    """非 MessageAbortedError 的 assistant error → error → 命中异常规则。"""

    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(error={"name": "APIError", "data": {"message": "rate limit exceeded"}}),
        ]
    )
    result = _analyze(archive)
    assert result.state == "error"
    assert result.state == "error"
    assert [hit.state for hit in result.state_hits] == ["error"]
    assert result.match_types == ["session_state"]
    assert result.matched is True


def test_tool_error_count_matches_kilo_definition():
    """工具错误数 = state.status=="error" 的 tool 数；错误率 = 错误数/总数。"""

    archive = make_archive(messages=[user_message(), assistant_message(parts=many_tool_parts(total=10, errors=2))])
    evidence = derive_state(archive)
    assert evidence.failed_tools == 2

    result = _analyze(archive, metric_rules=(parse_metric_rule("工具错误率≥5%", "tool_error_rate>=0.05"),))
    assert result.tool_calls == 10
    assert result.tool_errors == 2
    assert result.tool_error_rate == 0.2
    assert "tool_error_rate" in result.match_types


def test_invalid_state_rule_is_rejected():
    assert parse_state_rule("bad", "oops") is None
    assert parse_state_rule("bad", "") is None


def test_match_state_rules_exact_state():
    archive = make_archive(messages=[user_message(), assistant_message(parts=[text_part("ok")])])
    evidence = derive_state(archive)
    assert match_state_rules(evidence, (COMPLETED_RULE,)) == ["正常执行完成的数据"]
    assert match_state_rules(evidence, (ERROR_RULE,)) == []

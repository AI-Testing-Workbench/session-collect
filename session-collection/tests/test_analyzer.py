"""分析器判定测试：正则规则与数据规则任一命中才产生 match_types。"""

from __future__ import annotations

from app.analyzer import analyze_session
from app.metric_rules import parse_metric_rule
from app.patterns import PatternRule
from tests.fixtures import (
    assistant_message,
    make_archive,
    many_tool_parts,
    retry_part,
    text_part,
    tool_part,
    user_message,
)

ABNORMAL = (PatternRule(name="boom", category="abnormal", regex=r"\bBOOM\b", description="测试异常规则"),)
SUCCESS = (PatternRule(name="done", category="success", regex=r"\bDONE\b", description="测试成功规则"),)
RATE_LIMIT = (PatternRule(name="rate_limited", category="abnormal", regex=r"rate limited", description="测试重试规则"),)


def analyze(archive, *, abnormal_rules=ABNORMAL, success_rules=SUCCESS, **kwargs):
    return analyze_session(
        archive,
        sandbox_id="sbx-test",
        abnormal_rules=abnormal_rules,
        success_rules=success_rules,
        **kwargs,
    )


def test_no_regex_hit_is_not_matched():
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("普通的完成说明")])]))

    assert result.state == "completed"
    assert result.match_types == []
    assert result.matched is False


def test_success_rule_hit_matches_completed():
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("任务 DONE 了")])]))

    assert result.match_types == ["completed"]
    assert [hit.rule for hit in result.success_hits] == ["done"]


def test_abnormal_rule_hit_matches_abnormal():
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("出现 BOOM")])]))

    assert result.match_types == ["abnormal"]
    assert [hit.rule for hit in result.abnormal_hits] == ["boom"]


def test_both_rule_types_can_match():
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("BOOM 之后 DONE")])]))

    assert result.match_types == ["abnormal", "completed"]


def test_tool_error_rate_without_data_rule_is_not_matched():
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(parts=many_tool_parts(total=20, errors=1))])
    )

    assert result.tool_calls == 20
    assert result.tool_errors == 1
    assert result.tool_error_rate == 0.05
    assert result.match_types == []


def test_data_rule_matches_tool_error_rate_threshold():
    rule = parse_metric_rule("rate_5", "tool_error_rate>=0.05")
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(parts=many_tool_parts(total=20, errors=1))]),
        metric_rules=[rule],
    )

    assert result.match_types == ["tool_error_rate"]
    assert [hit.rule for hit in result.metric_hits] == ["rate_5"]
    assert result.metric_hits[0].value == 0.05
    assert result.matched is True


def test_data_rule_below_threshold_is_not_matched():
    rule = parse_metric_rule("rate_10", "tool_error_rate>=0.1")
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(parts=many_tool_parts(total=20, errors=1))]),
        metric_rules=[rule],
    )

    assert result.metric_hits == []
    assert result.match_types == []


def test_data_rule_and_regex_can_match_together():
    rule = parse_metric_rule("errors_gt_0", "tool_errors>0")
    result = analyze(
        make_archive(
            messages=[
                user_message(),
                assistant_message(parts=[tool_part(status="error", error="BOOM"), *many_tool_parts(total=10, errors=2)]),
            ]
        ),
        metric_rules=[rule],
    )

    assert result.match_types == ["abnormal", "data_metric"]
    assert [hit.rule for hit in result.metric_hits] == ["errors_gt_0"]


def test_data_rule_on_a_normal_session_collects_it():
    """数据规则可以单独采集一条文本无异常的会话。"""

    rule = parse_metric_rule("rate_5", "tool_error_rate>=0.05")
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(parts=many_tool_parts(total=10, errors=1))]),
        abnormal_rules=(),
        success_rules=(),
        metric_rules=[rule],
    )

    assert result.match_types == ["tool_error_rate"]
    assert result.matched is True


def test_no_rules_means_no_match_even_with_error_text():
    """没有下发任何规则时，即便文本里出现异常也不采集（无内置规则）。"""

    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(
                parts=[tool_part(output="Traceback (most recent call last):\n  File \"a.py\"\nValueError: boom")]
            ),
        ]
    )

    result = analyze_session(archive, sandbox_id="sbx-test")

    assert result.state == "completed"
    assert result.match_types == []
    assert result.abnormal_hits == []


def test_tool_error_text_is_scanned_by_rules():
    result = analyze(
        make_archive(
            messages=[user_message(), assistant_message(parts=[tool_part(status="error", error="BOOM failed")])]
        )
    )

    assert result.match_types == ["abnormal"]
    assert any(hit.field == "tool_error" for hit in result.abnormal_hits)


def test_assistant_error_text_is_scanned_by_rules():
    result = analyze(
        make_archive(
            messages=[
                user_message(),
                assistant_message(error={"name": "APIError", "data": {"message": "BOOM happened"}}),
            ]
        )
    )

    assert result.state == "error"
    assert result.match_types == ["abnormal"]
    assert any(hit.field == "assistant_error" for hit in result.abnormal_hits)


def test_aborted_session_without_rule_hit_is_not_matched():
    result = analyze(
        make_archive(
            messages=[
                user_message(),
                assistant_message(error={"name": "MessageAbortedError", "data": {"message": "aborted"}}),
            ]
        )
    )

    assert result.state == "user_abort"
    assert result.error_names == ["MessageAbortedError"]
    assert "user_abort" in result.abnormal_signals
    assert result.match_types == []
    assert result.matched is False


def test_aborted_session_with_rule_hit_is_matched():
    result = analyze(
        make_archive(
            messages=[
                user_message(),
                assistant_message(
                    parts=[text_part("BOOM")],
                    error={"name": "MessageAbortedError", "data": {"message": "aborted"}},
                ),
            ]
        )
    )

    assert result.state == "user_abort"
    assert result.match_types == ["abnormal"]


def test_unfinished_generation_without_rule_hit_is_not_matched():
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(completed=False, parts=[text_part("讲到一半")])])
    )

    assert result.state == "unfinished"
    assert "unfinished_generation" in result.abnormal_signals
    assert result.match_types == []


def test_unfinished_generation_with_rule_hit_is_matched():
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(completed=False, parts=[text_part("BOOM")])])
    )

    assert result.state == "unfinished"
    assert result.match_types == ["abnormal"]


def test_running_tool_without_rule_hit_is_not_matched():
    result = analyze(
        make_archive(
            messages=[user_message(), assistant_message(completed=False, parts=[tool_part(status="running")])]
        )
    )

    assert result.state == "unfinished"
    assert result.match_types == []
    assert any(signal.startswith("tool_unfinished:") for signal in result.abnormal_signals)


def test_retry_error_text_is_scanned_by_rules():
    archive = make_archive(messages=[user_message(), assistant_message(parts=[retry_part()])])

    no_hit = analyze(archive)
    assert no_hit.retry_count == 1
    assert no_hit.match_types == []
    assert any(signal.startswith("llm_retry:") for signal in no_hit.abnormal_signals)

    with_hit = analyze(archive, abnormal_rules=RATE_LIMIT)
    assert with_hit.match_types == ["abnormal"]
    assert any(hit.field == "retry_error" for hit in with_hit.abnormal_hits)


def test_empty_session():
    result = analyze(make_archive(messages=[]))

    assert result.state == "empty"
    assert result.match_types == []


def test_signature_changes_with_rule_hits():
    base = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("ok")])]))
    more = analyze(
        make_archive(
            messages=[user_message(), assistant_message(parts=[text_part("BOOM")])],
            updated=base.updated_at + 10_000,
        )
    )

    assert base.signature != more.signature


def test_payload_dict_is_camel_case():
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=[text_part("DONE")])]))
    data = result.to_dict()

    assert data["sessionId"] == "ses_test"
    assert data["sandboxId"] == "sbx-test"
    assert data["matchTypes"] == ["completed"]
    assert isinstance(data["abnormalHits"], list)
    assert isinstance(data["metricHits"], list)

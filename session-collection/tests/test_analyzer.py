"""分析器判定规则测试。"""

from __future__ import annotations

from app.analyzer import analyze_session
from tests.fixtures import (
    assistant_message,
    make_archive,
    many_tool_parts,
    retry_part,
    text_part,
    tool_part,
    user_message,
)


def analyze(archive, **kwargs):
    return analyze_session(archive, sandbox_id="sbx-test", **kwargs)


def test_clean_completed_session_matches_completed():
    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(parts=[tool_part(output="All tests passed"), text_part("搞定，测试全绿。")]),
        ]
    )
    result = analyze(archive)

    assert result.status == "completed"
    assert result.tool_calls == 1
    assert result.tool_errors == 0
    assert result.match_types == ["completed"]
    assert result.tool_error_rate == 0


def test_tool_error_rate_at_five_percent_matches():
    parts = many_tool_parts(total=20, errors=1)
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=parts)]))

    assert result.tool_calls == 20
    assert result.tool_errors == 1
    assert result.tool_error_rate == 0.05
    assert "tool_error_rate" in result.match_types
    assert "completed" not in result.match_types  # 有工具失败 → 不算正常完成
    assert "abnormal" not in result.match_types  # 单次工具失败不算致命异常


def test_tool_error_rate_below_threshold_not_matched():
    parts = many_tool_parts(total=21, errors=1)
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=parts)]))

    assert result.tool_error_rate < 0.05
    assert result.match_types == []


def test_custom_threshold_and_min_calls():
    parts = many_tool_parts(total=4, errors=1)  # 25%
    result = analyze(make_archive(messages=[user_message(), assistant_message(parts=parts)]), tool_error_rate_threshold=0.3)
    assert "tool_error_rate" not in result.match_types

    only_one = many_tool_parts(total=1, errors=1)
    result = analyze(
        make_archive(messages=[user_message(), assistant_message(parts=only_one)]), min_tool_calls=3
    )
    assert "tool_error_rate" not in result.match_types


def test_traceback_in_tool_output_is_abnormal():
    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(
                parts=[
                    tool_part(
                        output="Traceback (most recent call last):\n  File \"a.py\", line 3\nValueError: boom",
                    )
                ]
            ),
        ]
    )
    result = analyze(archive)

    assert result.status == "completed"  # 消息流本身收尾正常
    assert "abnormal" in result.match_types
    assert "completed" not in result.match_types
    rules = {hit.rule for hit in result.abnormal_hits}
    assert "python_traceback" in rules
    assert "exception_raised" in rules
    assert any(hit.field == "tool_output" for hit in result.abnormal_hits)


def test_assistant_api_error_is_failed_and_abnormal():
    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(
                error={"name": "APIError", "data": {"message": "upstream 502", "isRetryable": True}},
                parts=[text_part("partial")],
            ),
        ]
    )
    result = analyze(archive)

    assert result.status == "failed"
    assert result.error_count == 1
    assert result.error_names == ["APIError"]
    assert "abnormal" in result.match_types
    assert "completed" not in result.match_types


def test_aborted_session_is_abnormal():
    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(error={"name": "MessageAbortedError", "data": {"message": "aborted"}}),
        ]
    )
    result = analyze(archive)

    assert result.status == "aborted"
    assert "abnormal" in result.match_types
    assert "user_abort" in result.abnormal_signals


def test_unfinished_generation_is_abnormal():
    archive = make_archive(messages=[user_message(), assistant_message(completed=False, parts=[text_part("讲到一半")])])
    result = analyze(archive)

    assert result.status == "unfinished"
    assert "abnormal" in result.match_types
    assert "unfinished_generation" in result.abnormal_signals


def test_running_tool_without_other_signals_not_matched():
    archive = make_archive(
        messages=[user_message(), assistant_message(completed=False, parts=[tool_part(status="running")])]
    )
    result = analyze(archive)

    assert result.status == "unfinished"
    assert result.match_types == []
    assert any(signal.startswith("tool_unfinished:") for signal in result.abnormal_signals)


def test_retry_part_is_abnormal():
    archive = make_archive(messages=[user_message(), assistant_message(parts=[retry_part()])])
    result = analyze(archive)

    assert result.retry_count == 1
    assert "abnormal" in result.match_types


def test_command_failed_output_signal():
    archive = make_archive(
        messages=[
            user_message(),
            assistant_message(parts=[tool_part(output="npm ERR! Test failed\nProcess exited with code 1")]),
        ]
    )
    result = analyze(archive)
    assert "command_failed" in {hit.rule for hit in result.abnormal_hits}


def test_empty_session():
    result = analyze(make_archive(messages=[]))
    assert result.status == "empty"
    assert result.match_types == []


def test_signature_changes_with_content():
    base = analyze(make_archive(messages=[user_message(), assistant_message(parts=[tool_part(output="ok")])]))
    more = analyze(
        make_archive(
            messages=[user_message(), assistant_message(parts=many_tool_parts(total=2, errors=0))],
            updated=base.updated_at + 10_000,
        )
    )
    assert base.signature != more.signature


def test_payload_dict_is_camel_case():
    result = analyze(make_archive())
    data = result.to_dict()
    assert data["sessionId"] == "ses_test"
    assert data["sandboxId"] == "sbx-test"
    assert data["toolErrorRate"] == 0
    assert data["matchTypes"] == ["completed"]
    assert isinstance(data["toolStats"], list)

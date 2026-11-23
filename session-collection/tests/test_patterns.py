"""正则规则集测试。"""

from __future__ import annotations

from app.patterns import ABNORMAL_RULES, SUCCESS_RULES, scan_text


def test_traceback_hit_snippet_is_single_line():
    text = "line1\nTraceback (most recent call last):\n  File a.py\n"
    hits = scan_text(text, rules=ABNORMAL_RULES, field="text", message_id="msg_1")

    assert hits
    assert all("\n" not in hit.snippet for hit in hits)
    traceback_hits = [hit for hit in hits if hit.rule == "python_traceback"]
    assert traceback_hits[0].snippet == "Traceback (most recent call last):"
    assert traceback_hits[0].message_id == "msg_1"
    assert traceback_hits[0].category == "abnormal"


def test_hits_are_capped_per_rule():
    text = "\n".join(f"ValueError: failure {i}" for i in range(10))
    hits = scan_text(text, rules=ABNORMAL_RULES, field="text")
    exception_hits = [hit for hit in hits if hit.rule == "exception_raised"]
    assert len(exception_hits) == 3


def test_success_rules():
    hits = scan_text("42 passed\nBUILD SUCCESS", rules=SUCCESS_RULES, field="text")
    assert {hit.rule for hit in hits} == {"tests_passed", "build_success"}


def test_max_chars_limits_scanning():
    text = "x" * 5000 + "Traceback (most recent call last)"
    assert scan_text(text, rules=ABNORMAL_RULES, field="text", max_chars=1000) == []
    assert scan_text(text, rules=ABNORMAL_RULES, field="text", max_chars=6000)


def test_empty_text():
    assert scan_text(None, rules=ABNORMAL_RULES, field="text") == []
    assert scan_text("", rules=ABNORMAL_RULES, field="text") == []


def test_permission_and_timeout_rules():
    hits = scan_text("bash: permission denied\nnpm ERR! timeout exceeded", rules=ABNORMAL_RULES, field="tool_output")
    rules = {hit.rule for hit in hits}
    assert "permission_denied" in rules
    assert "timeout" in rules

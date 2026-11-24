"""正则文本证据引擎测试（规则由调用方提供，模块本身不内置规则）。"""

from __future__ import annotations

from app.patterns import PatternRule, scan_text

TRACEBACK = (
    PatternRule(name="python_traceback", category="abnormal", regex=r"Traceback \(most recent call last\)", description="堆栈"),
)
EXCEPTION = (
    PatternRule(
        name="exception_raised",
        category="abnormal",
        regex=r"\b[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\b\s*:\s*\S",
        description="异常行",
    ),
)
SUCCESS = (
    PatternRule(name="tests_passed", category="success", regex=r"\bpassed\b", description="测试通过", severity="info"),
    PatternRule(name="build_success", category="success", regex=r"BUILD SUCCESS", description="构建成功", severity="info"),
)
MIXED = (
    PatternRule(name="permission_denied", category="abnormal", regex=r"permission denied", description="权限不足"),
    PatternRule(name="timeout", category="abnormal", regex=r"timeout", description="超时", severity="warning"),
)


def test_hit_snippet_is_single_line():
    text = "line1\nTraceback (most recent call last):\n  File a.py\n"
    hits = scan_text(text, rules=TRACEBACK, field="text", message_id="msg_1")

    assert hits
    assert all("\n" not in hit.snippet for hit in hits)
    traceback_hits = [hit for hit in hits if hit.rule == "python_traceback"]
    assert traceback_hits[0].snippet == "Traceback (most recent call last):"
    assert traceback_hits[0].message_id == "msg_1"
    assert traceback_hits[0].category == "abnormal"


def test_hits_are_capped_per_rule():
    text = "\n".join(f"ValueError: failure {i}" for i in range(10))
    hits = scan_text(text, rules=EXCEPTION, field="text")
    exception_hits = [hit for hit in hits if hit.rule == "exception_raised"]
    assert len(exception_hits) == 3


def test_success_rules():
    hits = scan_text("42 passed\nBUILD SUCCESS", rules=SUCCESS, field="text")
    assert {hit.rule for hit in hits} == {"tests_passed", "build_success"}


def test_max_chars_limits_scanning():
    text = "x" * 5000 + "Traceback (most recent call last)"
    assert scan_text(text, rules=TRACEBACK, field="text", max_chars=1000) == []
    assert scan_text(text, rules=TRACEBACK, field="text", max_chars=6000)


def test_empty_text():
    assert scan_text(None, rules=TRACEBACK, field="text") == []
    assert scan_text("", rules=TRACEBACK, field="text") == []


def test_multiple_rules_on_one_text():
    hits = scan_text("bash: permission denied\nnpm ERR! timeout", rules=MIXED, field="tool_output")
    rules = {hit.rule for hit in hits}
    assert "permission_denied" in rules
    assert "timeout" in rules

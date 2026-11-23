"""正则规则集：用于在 session 文本/工具输出里识别异常与成功标记。

设计原则：
* 规则只做"文本证据"判定，结构化的判定（assistant 报错、工具状态、是否
  ``time.completed``）在 ``analyzer`` 里做，两者互补；
* 所有规则都是无副作用的多行匹配，命中后只取命中的那一行做摘要；
* 单条规则对同一字段最多保留 ``MAX_HITS_PER_RULE`` 条，避免刷屏。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Literal

from .models import PatternHit

MAX_HITS_PER_RULE = 3
SNIPPET_MAX_CHARS = 200


@dataclass(frozen=True, slots=True)
class PatternRule:
    """一条可执行的正则规则。"""

    name: str
    category: Literal["abnormal", "success"]
    regex: str
    description: str
    severity: Literal["error", "warning", "info"] = "error"
    flags: int = re.IGNORECASE | re.MULTILINE

    def compile(self) -> re.Pattern[str]:
        return re.compile(self.regex, self.flags)


# --------------------------------------------------------------------------- #
# 异常规则：默认覆盖 Python/Node/Go/shell/测试框架最常见的失败文本
# --------------------------------------------------------------------------- #
ABNORMAL_RULES: tuple[PatternRule, ...] = (
    PatternRule(
        name="python_traceback",
        category="abnormal",
        regex=r"Traceback \(most recent call last\)",
        description="Python 未捕获异常堆栈",
    ),
    PatternRule(
        name="exception_raised",
        category="abnormal",
        regex=r"\b[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\b\s*:\s*\S",
        description="形如 `ValueError: xxx` 的异常信息",
    ),
    PatternRule(
        name="unhandled_exception",
        category="abnormal",
        regex=r"\bUnhandled (?:PromiseRejection|'error' event|exception|rejection)\b",
        description="Node/运行时未处理的异常或拒绝",
    ),
    PatternRule(
        name="go_panic",
        category="abnormal",
        regex=r"\bpanic:\s|\bfatal error:\s",
        description="Go panic / fatal error",
    ),
    PatternRule(
        name="fatal_error",
        category="abnormal",
        regex=r"\bfatal(?: error)?\b",
        description="致命错误",
    ),
    PatternRule(
        name="command_failed",
        category="abnormal",
        regex=(
            r"\bcommand failed\b"
            r"|\bexit code\s*[:=]?\s*[1-9]\d*\b"
            r"|\b(?:exited|exit) with (?:code|status) [1-9]\d*\b"
            r"|\bnon-zero exit\b"
            r"|\bProcess exited with code [1-9]\d*"
        ),
        description="命令执行失败/非零退出码",
    ),
    PatternRule(
        name="permission_denied",
        category="abnormal",
        regex=r"\bpermission denied\b|\bEACCES\b|\bEPERM\b|\baccess is denied\b|\bOperation not permitted\b",
        description="权限不足",
    ),
    PatternRule(
        name="timeout",
        category="abnormal",
        regex=r"\btimed? ?out\b|\btimeout(?:ed)?\b|\bETIMEDOUT\b|\bdeadline exceeded\b",
        description="超时",
        severity="warning",
    ),
    PatternRule(
        name="connection_failure",
        category="abnormal",
        regex=(
            r"\bECONNREFUSED\b|\bECONNRESET\b|\bENOTFOUND\b|\bEPIPE\b"
            r"|\bconnection refused\b|\bnetwork is unreachable\b|\bsocket hang up\b"
        ),
        description="网络/连接失败",
    ),
    PatternRule(
        name="out_of_memory",
        category="abnormal",
        regex=r"\bout of memory\b|\bOOMKilled\b|\bCannot allocate memory\b|\bheap out of memory\b",
        description="内存不足",
    ),
    PatternRule(
        name="rate_limited",
        category="abnormal",
        regex=r"\brate limit(?:ed|ing)? (?:exceeded|reached)\b|\btoo many requests\b|\bquota exceeded\b",
        description="限流/配额超限",
        severity="warning",
    ),
    PatternRule(
        name="test_failure",
        category="abnormal",
        regex=(
            r"\bAssertionError\b"
            r"|\b\d+\s+(?:failed|failing|failure)\b"
            r"|\bFAILED\b"
            r"|\bFAIL\s+[A-Za-z0-9_.:/\\-]+"
        ),
        description="测试/校验失败",
    ),
    PatternRule(
        name="missing_dependency",
        category="abnormal",
        regex=(
            r"\bModuleNotFoundError\b|\bImportError\b|\bCannot find module\b"
            r"|\bNo such file or directory\b|\bcommand not found\b"
        ),
        description="依赖/文件/命令缺失",
        severity="warning",
    ),
    PatternRule(
        name="tool_call_broken",
        category="abnormal",
        regex=r"\bInvalidToolInput\b|\bTool not found\b|\bUnknown tool\b|\bmodel did not call a tool\b",
        description="工具调用协议异常",
    ),
)


# --------------------------------------------------------------------------- #
# 成功规则：只作为"正常完成"的辅助证据（结构化判定为主）
# --------------------------------------------------------------------------- #
SUCCESS_RULES: tuple[PatternRule, ...] = (
    PatternRule(
        name="tests_passed",
        category="success",
        regex=r"\b\d+\s+passed\b|\ball tests passed\b|\b0 failed\b|\bPASSED\b",
        description="测试全部通过",
        severity="info",
    ),
    PatternRule(
        name="build_success",
        category="success",
        regex=r"\bBUILD SUCCESS\b|\bbuild succeeded\b|\bcompiled successfully\b|\bBuild complete\b",
        description="构建成功",
        severity="info",
    ),
    PatternRule(
        name="task_done",
        category="success",
        regex=r"\b(?:task|work|implementation) (?:is )?(?:completed|done)\b|\bcompleted successfully\b|\ball done\b",
        description="任务完成标记",
        severity="info",
    ),
)

@lru_cache(maxsize=1024)
def _compile_pattern(regex: str, flags: int) -> re.Pattern[str]:
    """按 (regex, flags) 缓存编译结果——支持动态规则（同名不同式）安全复用。"""

    return re.compile(regex, flags)


def _snippet(text: str, start: int, end: int) -> str:
    """取命中位置所在行作为摘要（单行、去空白、限长）。"""

    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    snippet = " ".join(text[line_start:line_end].split())
    if len(snippet) > SNIPPET_MAX_CHARS:
        snippet = snippet[: SNIPPET_MAX_CHARS - 1] + "…"
    return snippet


def scan_text(
    text: str | None,
    *,
    rules: Iterable[PatternRule],
    field: str,
    message_id: str | None = None,
    max_chars: int = 20_000,
) -> list[PatternHit]:
    """在给定文本上执行规则集，返回命中列表。

    ``max_chars`` 用于限制扫描长度：超长工具输出只扫前 N 个字符，避免单次
    扫描被巨量日志拖慢（命中通常出现在前部）。
    """

    if not text:
        return []
    sample = text if len(text) <= max_chars else text[:max_chars]
    hits: list[PatternHit] = []
    for rule in rules:
        pattern = _compile_pattern(rule.regex, rule.flags)
        count = 0
        for match in pattern.finditer(sample):
            hits.append(
                PatternHit(
                    rule=rule.name,
                    category=rule.category,
                    severity=rule.severity,
                    field=field,
                    snippet=_snippet(sample, match.start(), match.end()),
                    message_id=message_id,
                )
            )
            count += 1
            if count >= MAX_HITS_PER_RULE:
                break
    return hits


def rule_by_name(name: str) -> PatternRule | None:
    for rule in (*ABNORMAL_RULES, *SUCCESS_RULES):
        if rule.name == name:
            return rule
    return None

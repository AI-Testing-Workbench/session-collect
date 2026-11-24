"""正则文本证据规则的执行引擎。

规则由 session-manager 下发；本模块只负责编译并执行匹配，不内置任何规则。
assistant 报错、工具状态、``time.completed`` 等结构化信息只用于 core/kilo
状态判定与诊断，不会被这里硬编码成异常。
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

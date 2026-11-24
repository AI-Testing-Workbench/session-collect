"""数据采集类规则：按结构化指标条件判定是否采集。

与正则规则（``patterns.py``）并列，是第二类采集规则：

* 正则规则对会话文本做 ``PatternRule`` 匹配，命中即采集；
* 数据规则对 session 的结构化指标做比较，条件成立即采集；

两者任一命中都会进入 ``match_types`` 并被上报/入库。指标比较的字段映射与
运算符语义是固定的数据规范（硬编码在本模块），规则只携带"指标 + 运算符 +
阈值"，由 ``session-manager`` 的 `threshold` 类别规则下发。

表达式语法：``<metric><op><value>``，例如

* ``tool_error_rate>=0.05`` —— 工具错误率不低于 5%
* ``tool_errors>2`` —— 工具失败次数大于 2
* ``retry_count>=1`` —— 至少发生一次 LLM 重试

支持指标见 :data:`METRIC_FIELDS`；支持运算符 ``>=`` / ``>`` / ``<=`` / ``<`` /
``==`` / ``!=``。非法指标、非法运算符、非法数值（如阈值为负）会被跳过。
"""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .models import MetricHit, SessionAnalysis

# 指标名 → SessionAnalysis 上的字段名 + 值域约束。这是固定的数据规范：
# 新增指标只需要在这里登记，规则本身只写指标名和阈值。
METRIC_FIELDS: dict[str, tuple[str, float | None, float | None]] = {
    # metric: (字段, 最小值, 最大值)；None 表示无界
    "tool_error_rate": ("tool_error_rate", 0.0, 1.0),
    "tool_errors": ("tool_errors", 0.0, None),
    "tool_calls": ("tool_calls", 0.0, None),
    "error_count": ("error_count", 0.0, None),
    "retry_count": ("retry_count", 0.0, None),
    "duration_ms": ("duration_ms", 0.0, None),
    "assistant_messages": ("assistant_messages", 0.0, None),
    "user_messages": ("user_messages", 0.0, None),
}

OPERATORS: dict[str, Callable[[float, float], bool]] = {
    ">=": operator.ge,
    ">": operator.gt,
    "<=": operator.le,
    "<": operator.lt,
    "==": operator.eq,
    "!=": operator.ne,
}

# 先长后短，避免 >= 被 > 抢先匹配
_EXPR_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(>=|<=|==|!=|>|<)\s*(-?\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True, slots=True)
class MetricRule:
    """一条可执行的数据采集规则。"""

    name: str
    metric: str
    op: str
    value: float
    description: str = ""
    severity: str = "error"

    @property
    def expression(self) -> str:
        return f"{self.metric}{self.op}{self.value:g}"

    def evaluate(self, analysis: SessionAnalysis) -> MetricHit | None:
        """按指标条件比较；条件成立返回命中记录，否则返回 None。

        ``duration_ms`` 等可为 None 的字段在缺失时按 0 处理，避免误命中
        ``!=`` / ``<`` 这类负向条件。
        """
        field, _, _ = METRIC_FIELDS[self.metric]
        raw: Any = getattr(analysis, field, None)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raw = 0
        actual = float(raw)
        if not OPERATORS[self.op](actual, self.value):
            return None
        return MetricHit(
            rule=self.name,
            metric=self.metric,
            operator=self.op,
            threshold=self.value,
            value=actual,
            severity=self.severity,  # type: ignore[arg-type]
        )


def parse_metric_rule(
    name: str,
    pattern: str,
    *,
    description: str = "",
    severity: str = "error",
) -> MetricRule | None:
    """把 ``tool_error_rate>=0.05`` 这类表达式解析成 ``MetricRule``；非法返回 None。"""

    match = _EXPR_RE.fullmatch(pattern or "")
    if match is None:
        return None
    metric, op, raw_value = match.groups()
    if metric not in METRIC_FIELDS or op not in OPERATORS:
        return None
    try:
        value = float(raw_value)
    except ValueError:
        return None
    _, low, high = METRIC_FIELDS[metric]
    if (low is not None and value < low) or (high is not None and value > high):
        return None
    return MetricRule(
        name=name,
        metric=metric,
        op=op,
        value=value,
        description=description,
        severity=severity if severity in ("error", "warning", "info") else "error",
    )


def evaluate_metric_rules(
    analysis: SessionAnalysis,
    rules: tuple[MetricRule, ...] | list[MetricRule],
) -> list[MetricHit]:
    """对所有数据规则求值，返回命中列表（保持规则顺序）。"""

    hits: list[MetricHit] = []
    for rule in rules:
        hit = rule.evaluate(analysis)
        if hit is not None:
            hits.append(hit)
    return hits


def match_type_for(metric: str) -> str:
    """数据规则命中写入 matchTypes 的标签：直接以指标名标识，工具错误率保持
    ``tool_error_rate``，其余指标统一为 ``data_metric``。"""

    return "tool_error_rate" if metric == "tool_error_rate" else "data_metric"


def extract_rule_fields(rule: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """从 manager 返回的规则对象里提取 ``(name, pattern, description, severity)``。"""

    name = str(rule.get("name") or "").strip()
    pattern = str(rule.get("pattern") or "").strip()
    description = str(rule.get("description") or "") or f"来自 session-manager 的规则 #{rule.get('id')}"
    severity = str(rule.get("severity") or "error")
    return name, pattern, description, severity

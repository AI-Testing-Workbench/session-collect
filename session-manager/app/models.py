"""HTTP 接口的请求/响应模型（Pydantic）。"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

# 数据规则（threshold 类别）的 pattern 形如 <metric><op><value>，如 tool_error_rate>=0.05
THRESHOLD_PATTERN = r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(>=|<=|==|!=|>|<)\s*(-?\d+(?:\.\d+)?)\s*$"

# 状态规则（state 类别）：语义对齐 testagent-core status.ts:10 的 IdleReason。
# unfinished 是 core 尚未 idle 的中间态，供采集侧按需配置。
STATE_VALUES = ("completed", "user_abort", "error", "unfinished", "empty")

# 允许的数据指标及值域：None 表示无上界。与采集侧 metric_rules.METRIC_FIELDS 保持一致。
THRESHOLD_METRICS: dict[str, tuple[float | None, float | None]] = {
    "tool_error_rate": (0.0, 1.0),
    "tool_errors": (0.0, None),
    "tool_calls": (0.0, None),
    "error_count": (0.0, None),
    "retry_count": (0.0, None),
    "duration_ms": (0.0, None),
    "assistant_messages": (0.0, None),
    "user_messages": (0.0, None),
}


def validate_pattern(category: str, pattern: str) -> str:
    """按类别校验 pattern：state 校验 IdleReason、threshold 校验数据规则表达式，
    其余按正则校验。

    返回规范化后的 pattern（threshold 规范阈值、state 转小写）；非法时抛 ValueError。
    """

    if category == "state":
        value = pattern.strip().lower()
        if value not in STATE_VALUES:
            raise ValueError(f"state 规则的 pattern 必须是以下之一: {', '.join(STATE_VALUES)}")
        return value
    if category == "threshold":
        match = re.fullmatch(THRESHOLD_PATTERN, pattern.strip())
        if match is None:
            raise ValueError(
                "threshold 规则的 pattern 必须形如 tool_error_rate>=0.05（<指标><运算符><数值>）"
            )
        metric, op, raw_value = match.groups()
        if metric not in THRESHOLD_METRICS:
            raise ValueError(f"未知指标: {metric}（可用指标: {', '.join(THRESHOLD_METRICS)}）")
        value = float(raw_value)
        low, high = THRESHOLD_METRICS[metric]
        if (low is not None and value < low) or (high is not None and value > high):
            raise ValueError(f"指标 {metric} 的阈值不在允许范围内（{low} ~ {high}）")
        return f"{metric}{op}{value:g}"
    try:
        re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except re.error as exc:
        raise ValueError(f"非法正则表达式: {exc}") from exc
    return pattern


class RuleCreate(BaseModel):
    """新增采集规则。

    * ``category=state``：``pattern`` 为 core/kilo 的 IdleReason 状态值
      （completed / user_abort / error / unfinished / empty），按真实状态字段判定，
      不依赖正则文本；
    * ``category=abnormal`` / ``success``：``pattern`` 为正则表达式（文本证据）；
    * ``category=threshold``：``pattern`` 为数据规则表达式 ``<指标><运算符><数值>``，
      如 ``tool_error_rate>=0.05``，采集侧按固定数据规范比较指标，条件成立即采集。
    """

    name: str = Field(min_length=1, max_length=128, description="规则名（唯一）")
    category: Literal["state", "abnormal", "success", "threshold"] = Field(
        default="abnormal",
        description="state=状态规则（core/kilo IdleReason） / abnormal=异常正则 / success=成功正则 / threshold=数据规则",
    )
    pattern: str = Field(min_length=1, description="IdleReason 状态值（state） / 正则（abnormal/success） / 数据表达式（threshold）")
    severity: Literal["error", "warning", "info"] = "error"
    description: str | None = Field(default=None, max_length=512)
    enabled: bool = True

    @model_validator(mode="after")
    def _validate_pattern(self) -> "RuleCreate":
        self.pattern = validate_pattern(self.category, self.pattern)
        return self


class RuleUpdate(BaseModel):
    """编辑采集规则（部分更新：只给的字段会被修改）。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    category: Literal["state", "abnormal", "success", "threshold"] | None = None
    pattern: str | None = Field(default=None, min_length=1)
    severity: Literal["error", "warning", "info"] | None = None
    description: str | None = Field(default=None, max_length=512)
    enabled: bool | None = None


class CollectionSession(BaseModel):
    """采集服务回写的单条 session 数据（session-collection 的 SessionAnalysis.to_dict()）。"""

    sessionId: str = Field(min_length=1, alias="sessionId")
    sandboxId: str = Field(default="", alias="sandboxId")
    title: str | None = None
    state: str | None = Field(default=None, description="core/kilo IdleReason 语义状态")
    matchTypes: list[str] = Field(default_factory=list)
    toolCalls: int = 0
    toolErrors: int = 0
    toolErrorRate: float = 0.0
    errorCount: int = 0
    retryCount: int = 0
    updatedAt: int | None = Field(default=None, description="session 最后更新时间（毫秒）")
    metricHits: list[dict[str, Any]] = Field(default_factory=list, description="数据规则命中详情")
    stateHits: list[dict[str, Any]] = Field(default_factory=list, description="状态规则命中详情")

    model_config = {"populate_by_name": True, "extra": "allow"}


class CollectionIngest(BaseModel):
    """采集数据批量写入。"""

    scanId: str | None = None
    sandboxId: str | None = Field(default=None, description="批量级沙箱 ID（session 未带时兜底）")
    collectedAt: int | None = Field(default=None, description="采集时间（毫秒），缺省用服务端当前时间")
    sessions: list[CollectionSession] = Field(default_factory=list, min_length=0)


class TimeRangeQuery(BaseModel):
    """按时间段查询（也支持 GET query 参数，见 api.py）。"""

    startTime: int | None = Field(default=None, description="起始时间（毫秒，含）")
    endTime: int | None = Field(default=None, description="结束时间（毫秒，不含）")
    sandboxId: str | None = None
    state: str | None = None
    sessionId: str | None = None
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)

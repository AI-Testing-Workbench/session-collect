"""HTTP 接口的请求/响应模型（Pydantic）。"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

# threshold 类别规则的 pattern 形如 tool_error_rate>=0.05（0 < 阈值 <= 1）
THRESHOLD_PATTERN = r"^tool_error_rate\s*>=\s*(\d+(?:\.\d+)?)$"


def validate_pattern(category: str, pattern: str) -> str:
    """按类别校验 pattern：threshold 校验阈值表达式，其余按正则校验。

    返回规范化后的 pattern（threshold 会把 ``tool_error_rate >= 0.10`` 规范成
    ``tool_error_rate>=0.1``）；非法时抛 ValueError。
    """

    if category == "threshold":
        match = re.fullmatch(THRESHOLD_PATTERN, pattern.strip())
        value = float(match.group(1)) if match else 0.0
        if not (0 < value <= 1):
            raise ValueError("threshold 规则的 pattern 必须形如 tool_error_rate>=0.05（0 < 阈值 <= 1）")
        return f"tool_error_rate>={value:g}"
    try:
        re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except re.error as exc:
        raise ValueError(f"非法正则表达式: {exc}") from exc
    return pattern


class RuleCreate(BaseModel):
    """新增采集规则。

    * ``category=abnormal`` / ``success``：``pattern`` 为正则表达式；
    * ``category=threshold``：``pattern`` 为阈值表达式 ``tool_error_rate>=<阈值>``，
      采集侧解析后用它覆盖本地的工具错误率阈值。
    """

    name: str = Field(min_length=1, max_length=128, description="规则名（唯一）")
    category: Literal["abnormal", "success", "threshold"] = Field(
        default="abnormal",
        description="abnormal=异常 / success=成功标记 / threshold=阈值判定",
    )
    pattern: str = Field(min_length=1, description="正则表达式（abnormal/success）或阈值表达式（threshold）")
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
    category: Literal["abnormal", "success", "threshold"] | None = None
    pattern: str | None = Field(default=None, min_length=1)
    severity: Literal["error", "warning", "info"] | None = None
    description: str | None = Field(default=None, max_length=512)
    enabled: bool | None = None


class CollectionSession(BaseModel):
    """采集服务回写的单条 session 数据（session-collection 的 SessionAnalysis.to_dict()）。"""

    sessionId: str = Field(min_length=1, alias="sessionId")
    sandboxId: str = Field(default="", alias="sandboxId")
    title: str | None = None
    status: str | None = None
    matchTypes: list[str] = Field(default_factory=list)
    toolCalls: int = 0
    toolErrors: int = 0
    toolErrorRate: float = 0.0
    errorCount: int = 0
    retryCount: int = 0
    updatedAt: int | None = Field(default=None, description="session 最后更新时间（毫秒）")

    model_config = {"populate_by_name": True, "extra": "allow"}


class CollectionIngest(BaseModel):
    """采集数据批量写入（兼容单条：直接把单个 session 对象作为顶层也接受）。"""

    scanId: str | None = None
    sandboxId: str | None = Field(default=None, description="批量级沙箱 ID（session 未带时兜底）")
    collectedAt: int | None = Field(default=None, description="采集时间（毫秒），缺省用服务端当前时间")
    sessions: list[CollectionSession] = Field(default_factory=list, min_length=0)

    @model_validator(mode="before")
    @classmethod
    def _accept_single_session(cls, data: Any) -> Any:
        """顶层直接是单个 session 对象（含 sessionId）时自动包装成批量。"""

        if isinstance(data, dict) and "sessions" not in data and "sessionId" in data:
            session = {k: v for k, v in data.items() if k not in ("scanId", "collectedAt")}
            data = {**data, "sessions": [session]}
        return data


class TimeRangeQuery(BaseModel):
    """按时间段查询（也支持 GET query 参数，见 api.py）。"""

    startTime: int | None = Field(default=None, description="起始时间（毫秒，含）")
    endTime: int | None = Field(default=None, description="结束时间（毫秒，不含）")
    sandboxId: str | None = None
    status: str | None = None
    sessionId: str | None = None
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)

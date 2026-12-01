"""统一 API 响应封装。

所有 JSON 接口统一返回 ``{"returnCode", "errorMsg", "body"}``：
- 成功：returnCode=SUC0000，errorMsg=None，body 为业务数据（无数据为 None）。
- 失败：returnCode 为 BEE 段错误码，errorMsg 为可读原因，body=None。

HTTP 状态码保持各接口现状，仅统一 JSON 结构。
"""

from __future__ import annotations

from typing import Any

SUC = "SUC0000"

# 内部错误码 -> 对外 returnCode
ERROR_CODE_MAP: dict[str, str] = {
    "VALIDATION_ERROR": "BEE0002",  # 参数校验失败
    "NOT_FOUND": "BEE0003",  # 资源不存在
    "INVALID_REGEX": "BEE0004",  # 正则非法
    "SCAN_IN_PROGRESS": "BEE0005",  # 任务执行中
    "AGENT_ERROR": "BEE0006",  # 下游 agent 故障
    "WRITE_FAILED": "BEE9999",  # 写入失败
    "INTERNAL_ERROR": "BEE9999",  # 内部错误
}
DEFAULT_ERROR = "BEE9999"


def map_error(code: str) -> str:
    """内部错误码映射到对外 returnCode，未知码归为通用错误。"""
    return ERROR_CODE_MAP.get(code, DEFAULT_ERROR)


def ok(body: Any = None) -> dict[str, Any]:
    """成功响应。"""
    return {"returnCode": SUC, "errorMsg": None, "body": body}


def fail(code: str, message: str) -> dict[str, Any]:
    """失败响应，body 恒为 None。"""
    return {"returnCode": map_error(code), "errorMsg": message, "body": None}

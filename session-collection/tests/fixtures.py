"""构造测试用 session 归档的最小工具集（结构对齐 /session/{id}/export）。"""

from __future__ import annotations

from typing import Any

BASE_TIME = 1_763_000_000_000


def user_message(text: str = "帮我跑一下测试", *, message_id: str = "msg_u1") -> dict[str, Any]:
    return {
        "info": {
            "id": message_id,
            "sessionID": "ses_test",
            "role": "user",
            "time": {"created": BASE_TIME},
            "agent": "build",
            "model": {"providerID": "test", "modelID": "test-model"},
        },
        "parts": [
            {
                "id": f"{message_id}_p1",
                "messageID": message_id,
                "sessionID": "ses_test",
                "type": "text",
                "text": text,
            }
        ],
    }


def assistant_message(
    *,
    message_id: str = "msg_a1",
    parts: list[dict[str, Any]] | None = None,
    completed: bool = True,
    error: dict[str, Any] | None = None,
    created: int = BASE_TIME + 1000,
) -> dict[str, Any]:
    time_info: dict[str, Any] = {"created": created}
    if completed:
        time_info["completed"] = created + 500
    info: dict[str, Any] = {
        "id": message_id,
        "sessionID": "ses_test",
        "role": "assistant",
        "time": time_info,
        "parentID": "msg_u1",
        "modelID": "test-model",
        "providerID": "test",
        "mode": "build",
        "agent": "build",
        "path": {"cwd": "/workspace", "root": "/workspace"},
        "cost": 0.01,
        "tokens": {
            "input": 1,
            "output": 1,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        },
        "finish": "stop",
    }
    if error:
        info["error"] = error
    return {"info": info, "parts": parts or []}


def text_part(text: str, *, part_id: str = "prt_t1", message_id: str = "msg_a1") -> dict[str, Any]:
    return {
        "id": part_id,
        "messageID": message_id,
        "sessionID": "ses_test",
        "type": "text",
        "text": text,
    }


def tool_part(
    *,
    tool: str = "bash",
    status: str = "completed",
    output: str = "",
    error: str = "",
    part_id: str = "prt_tool",
    message_id: str = "msg_a1",
    call_id: str = "call_1",
) -> dict[str, Any]:
    if status == "error":
        state: dict[str, Any] = {
            "status": "error",
            "input": {"command": "npm test"},
            "error": error or "command failed",
            "time": {"start": BASE_TIME, "end": BASE_TIME + 100},
        }
    elif status in ("pending", "running"):
        state = {"status": status, "input": {"command": "npm test"}, "raw": ""}
    else:
        state = {
            "status": "completed",
            "input": {"command": "npm test"},
            "output": output,
            "title": "npm test",
            "metadata": {},
            "time": {"start": BASE_TIME, "end": BASE_TIME + 100},
        }
    return {
        "id": part_id,
        "messageID": message_id,
        "sessionID": "ses_test",
        "type": "tool",
        "callID": call_id,
        "tool": tool,
        "state": state,
    }


def retry_part(*, part_id: str = "prt_retry", error_name: str = "APIError") -> dict[str, Any]:
    return {
        "id": part_id,
        "messageID": "msg_a1",
        "sessionID": "ses_test",
        "type": "retry",
        "attempt": 1,
        "error": {"name": error_name, "data": {"message": "rate limited", "isRetryable": True}},
        "time": {"created": BASE_TIME},
    }


def make_archive(
    *,
    session_id: str = "ses_test",
    title: str = "测试会话",
    messages: list[dict[str, Any]] | None = None,
    created: int = BASE_TIME,
    updated: int = BASE_TIME + 5000,
) -> dict[str, Any]:
    return {
        "info": {
            "id": session_id,
            "slug": "test-session",
            "projectID": "prj_test",
            "directory": "/workspace",
            "title": title,
            "agent": "build",
            "model": {"id": "test-model", "providerID": "test"},
            "version": "0.0.0",
            "time": {"created": created, "updated": updated},
        },
        "messages": messages if messages is not None else [user_message(), assistant_message()],
    }


def many_tool_parts(total: int, errors: int, *, message_id: str = "msg_a1") -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for index in range(total):
        parts.append(
            tool_part(
                part_id=f"prt_{index}",
                call_id=f"call_{index}",
                message_id=message_id,
                status="error" if index < errors else "completed",
                output="ok" if index >= errors else "",
                error="command failed" if index < errors else "",
            )
        )
    return parts

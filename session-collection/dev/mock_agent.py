"""本地联调用的假 agent（不依赖 testagent，纯标准库）。

    python dev/mock_agent.py --port 4096
    python dev/mock_agent.py --port 4096 --password s3cret   # 模拟需要 Basic 鉴权的服务端
    python dev/mock_agent.py --port 4096 --idle              # 模拟"空闲期"（无运行中会话、最近活动在 1h 前）

提供与 testagent-core 一致的三个接口：

* ``GET /session``                会话列表（支持 ``start``/``limit``）
* ``GET /session/status``         运行中的会话（busy/retry）
* ``GET /session/{id}/export``    会话归档 ``{info, messages}``
* ``GET /session/{id}``           会话信息
* ``GET /session/{id}/message``   会话消息
* ``GET /testagent/server/auth``  服务端 Basic 凭据（token=null 表示未设密码）

``--password`` 非空时，除 ``/testagent/server/auth`` 外的接口都要求
``Authorization: Basic base64(username:password)``，与真实 testagent 一致。

内置 4 个样例会话，覆盖三种命中条件和"运行中"跳过逻辑。
"""

from __future__ import annotations

import argparse
import base64
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

NOW = int(time.time() * 1000)


def _text_part(pid: str, mid: str, text: str) -> dict:
    return {"id": pid, "messageID": mid, "sessionID": "ses", "type": "text", "text": text}


def _tool_part(index: int, *, status: str = "completed", output: str = "ok", error: str = "") -> dict:
    state: dict = {"status": status, "input": {"command": "npm test"}, "time": {"start": NOW, "end": NOW + 100}}
    if status == "completed":
        state |= {"output": output, "title": "npm test", "metadata": {}}
    elif status == "error":
        state |= {"error": error}
    return {
        "id": f"prt_tool_{index}",
        "messageID": "msg_a",
        "sessionID": "ses",
        "type": "tool",
        "callID": f"call_{index}",
        "tool": "bash",
        "state": state,
    }


def _session(sid: str, title: str, *, updated: int, parts: list[dict], completed: bool = True) -> dict:
    assistant_time = {"created": updated - 2_000}
    if completed:
        assistant_time["completed"] = updated - 1_000
    return {
        "info": {
            "id": sid,
            "slug": sid,
            "projectID": "prj_demo",
            "directory": "/workspace/demo",
            "title": title,
            "agent": "build",
            "model": {"id": "claude-sonnet-4", "providerID": "anthropic"},
            "version": "0.0.0",
            "time": {"created": updated - 60_000, "updated": updated},
        },
        "messages": [
            {
                "info": {
                    "id": "msg_u",
                    "sessionID": sid,
                    "role": "user",
                    "time": {"created": updated - 60_000},
                    "agent": "build",
                    "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4"},
                },
                "parts": [_text_part("prt_u", "msg_u", "帮我跑一下测试并修复失败用例")],
            },
            {
                "info": {
                    "id": "msg_a",
                    "sessionID": sid,
                    "role": "assistant",
                    "time": assistant_time,
                    "parentID": "msg_u",
                    "modelID": "claude-sonnet-4",
                    "providerID": "anthropic",
                    "mode": "build",
                    "agent": "build",
                    "path": {"cwd": "/workspace/demo", "root": "/workspace/demo"},
                    "cost": 0.02,
                    "tokens": {"input": 10, "output": 20, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                    "finish": "stop",
                },
                "parts": parts,
            },
        ],
    }


def build_dataset() -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    sessions: list[dict] = []
    archives: dict[str, dict] = {}

    def add(archive: dict, *, offset: int) -> None:
        sid = archive["info"]["id"]
        archives[sid] = archive
        sessions.append(archive["info"] | {"time": {"created": NOW - 60_000, "updated": NOW - offset}})

    # 1) 正常完成
    add(
        _session(
            "ses_demo_ok",
            "修复单测并确认通过",
            updated=NOW - 1_000,
            parts=[
                _tool_part(1, output="42 passed"),
                _text_part("prt_ok", "msg_a", "已修复 3 个失败用例，42 passed。"),
            ],
        ),
        offset=1_000,
    )

    # 2) 异常：工具输出里有 Python Traceback
    add(
        _session(
            "ses_demo_traceback",
            "排查构建脚本报错",
            updated=NOW - 120_000,
            parts=[
                _tool_part(
                    1,
                    output="Traceback (most recent call last):\n  File \"build.py\", line 12\nValueError: bad config",
                ),
                _text_part("prt_tb", "msg_a", "构建脚本报错了，需要修复。"),
            ],
        ),
        offset=120_000,
    )

    # 3) 工具错误率 20%（5 次调用 1 次失败）
    parts = [_tool_part(i, output="ok") for i in range(1, 5)]
    parts.insert(2, _tool_part(5, status="error", error="command failed with exit code 1"))
    add(
        _session("ses_demo_tool_error", "批量执行 e2e 用例", updated=NOW - 300_000, parts=parts),
        offset=300_000,
    )

    # 4) 运行中：不参与上报
    add(
        _session(
            "ses_demo_busy",
            "正在执行的会话",
            updated=NOW - 5_000,
            parts=[_tool_part(1)],
            completed=False,
        ),
        offset=5_000,
    )

    status = {"ses_demo_busy": {"type": "busy"}}
    return sessions, archives, status


SESSIONS, ARCHIVES, STATUS = build_dataset()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # 由 main() 按命令行参数注入；PASSWORD 为空表示不鉴权
    USERNAME = "opencode"
    PASSWORD = ""
    AUTH_REQUIRED = False
    AUTH_HEADER = ""

    def _authorized(self) -> bool:
        if not self.AUTH_REQUIRED:
            return True
        return self.headers.get("Authorization", "") == self.AUTH_HEADER

    def _json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        # 免凭据的自举接口：与 testagent 的 GET /testagent/server/auth 对齐
        if path == "/testagent/server/auth":
            self._json(
                {
                    "username": self.USERNAME,
                    "token": self.AUTH_HEADER.split(" ", 1)[1] if self.AUTH_REQUIRED else None,
                }
            )
            return

        if not self._authorized():
            self._json({"name": "Unauthorized", "data": {"message": "unauthorized"}}, 401)
            return

        if path == "/session":
            since = int((query.get("start") or ["0"])[0])
            limit = int((query.get("limit") or ["100"])[0])
            items = [item for item in SESSIONS if item["time"]["updated"] >= since]
            items.sort(key=lambda item: item["time"]["updated"], reverse=True)
            self._json(items[:limit])
            return

        if path == "/session/status":
            self._json(STATUS)
            return

        if path.startswith("/session/"):
            rest = path[len("/session/") :].split("/")
            sid = rest[0]
            archive = ARCHIVES.get(sid)
            if archive is None:
                self._json({"name": "NotFound", "data": {"message": f"session {sid} not found"}}, 404)
                return
            if len(rest) == 2 and rest[1] == "export":
                self._json(archive)
                return
            if len(rest) == 2 and rest[1] == "message":
                self._json(archive["messages"])
                return
            if len(rest) == 1:
                self._json(archive["info"])
                return

        self._json({"name": "NotFound", "data": {"message": path}}, 404)

    def log_message(self, fmt: str, *args: object) -> None:  # 安静一点
        print(f"[mock-agent] {fmt % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="假 agent 服务")
    parser.add_argument("--port", type=int, default=4096)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--username", default="opencode")
    parser.add_argument("--password", default="", help="非空时开启 Basic 鉴权（对应 OPENCODE_SERVER_PASSWORD）")
    parser.add_argument("--idle", action="store_true", help="模拟空闲期：清空运行状态并把最近活动时间推到 1 小时前")
    args = parser.parse_args()

    if args.idle:
        STATUS.clear()
        shift = 3_600_000
        for item in SESSIONS:
            for key in ("created", "updated"):
                if isinstance(item["time"].get(key), int):
                    item["time"][key] -= shift
        for archive in ARCHIVES.values():
            info = archive.get("info") or {}
            t = info.get("time") or {}
            for key in ("created", "updated"):
                if isinstance(t.get(key), int):
                    t[key] -= shift

    Handler.USERNAME = args.username
    Handler.PASSWORD = args.password
    Handler.AUTH_REQUIRED = bool(args.password)
    if args.password:
        raw = f"{args.username}:{args.password}".encode("utf-8")
        Handler.AUTH_HEADER = "Basic " + base64.b64encode(raw).decode("ascii")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    auth = "basic" if Handler.AUTH_REQUIRED else "off"
    print(
        f"[mock-agent] listening on http://{args.host}:{args.port}  auth={auth}  "
        f"sessions={[s['id'] for s in SESSIONS]}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()

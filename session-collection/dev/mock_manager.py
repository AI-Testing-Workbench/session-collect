"""本地联调用的假 session-manager（不依赖 TDSQL，纯标准库）。

    python dev/mock_manager.py --port 8091
    python dev/mock_manager.py --port 8091 --rules custom.json

* ``GET  /api/v1/rules?enabledOnly=true``  返回默认规则（与 session-manager
  首次启动写入 rule 表的三条默认规则一致，可用 --rules 换 JSON 文件）
* ``POST /api/v1/collections``             接收采集数据（内存保存，可 GET /received 查看）
* ``GET  /received``                       查看已收到的采集数据
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# 与 session-manager/app/db.py 的 DEFAULT_RULES 保持一致（异常 / 正常完成 / 工具错误率阈值）
DEFAULT_RULES = [
    {
        "id": 1,
        "name": "异常数据",
        "category": "abnormal",
        "pattern": (
            r"Traceback \(most recent call last\)"
            r"|\b[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\b\s*:\s*\S"
            r"|\bUnhandled (?:PromiseRejection|'error' event|exception|rejection)\b"
            r"|\bpanic:\s|\bfatal(?: error)?\b"
            r"|\bcommand failed\b|\bexit code\s*[:=]?\s*[1-9]\d*\b|\bnon-zero exit\b"
            r"|\bpermission denied\b|\baccess is denied\b"
            r"|\btimed? ?out\b|\btimeout(?:ed)?\b|\bdeadline exceeded\b"
            r"|\bECONNREFUSED\b|\bECONNRESET\b|\bconnection refused\b|\bsocket hang up\b"
            r"|\bout of memory\b|\bOOMKilled\b|\bheap out of memory\b"
            r"|\bAssertionError\b|\bFAILED\b|\bModuleNotFoundError\b|\bImportError\b"
            r"|\bNo such file or directory\b|\bcommand not found\b"
        ),
        "severity": "error",
        "description": "默认规则：session 文本/工具输出中出现异常证据（堆栈、异常类型、非零退出码等）",
        "enabled": True,
    },
    {
        "id": 2,
        "name": "正常执行完成的数据",
        "category": "success",
        "pattern": (
            r"\b\d+\s+passed\b|\ball tests passed\b|\b0 failed\b|\bPASSED\b"
            r"|\bBUILD SUCCESS\b|\bbuild succeeded\b|\bcompiled successfully\b|\bBuild complete\b"
            r"|\b(?:task|work|implementation) (?:is )?(?:completed|done)\b"
            r"|\bcompleted successfully\b|\ball done\b"
        ),
        "severity": "info",
        "description": "默认规则：session 中出现任务/测试/构建正常完成的标记",
        "enabled": True,
    },
    {
        "id": 3,
        "name": "工具错误率≥5%",
        "category": "threshold",
        "pattern": "tool_error_rate>=0.05",
        "severity": "error",
        "description": "默认规则：工具调用错误率 ≥ 5%（结构化判定，pattern 为阈值表达式）",
        "enabled": True,
    },
]

RECEIVED: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    RULES = DEFAULT_RULES

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/api/v1/rules":
            enabled_only = query.get("enabledOnly", ["false"])[0].lower() == "true"
            rules = [r for r in self.RULES if r.get("enabled") or not enabled_only]
            self._json({"count": len(rules), "rules": rules})
            return
        if parsed.path == "/received":
            self._json({"count": len(RECEIVED), "items": RECEIVED})
            return
        if parsed.path == "/health":
            self._json({"status": "ok", "mock": True})
            return
        self._json({"detail": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if parsed.path == "/api/v1/collections":
            try:
                payload = json.loads(raw)
            except ValueError:
                self._json({"detail": "bad json"}, 400)
                return
            sessions = payload.get("sessions") or []
            RECEIVED.append({"receivedAt": int(time.time() * 1000), **payload})
            print(f"[mock-manager] 收到采集数据: scanId={payload.get('scanId')} sessions={len(sessions)}", flush=True)
            self._json({"accepted": len(sessions), "affected": len(sessions)})
            return
        self._json({"detail": "not found"}, 404)

    def log_message(self, *args) -> None:  # 静默默认访问日志
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="mock session-manager")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--rules", help="自定义规则 JSON 文件（数组）")
    args = parser.parse_args()

    if args.rules:
        with open(args.rules, encoding="utf-8") as fh:
            Handler.RULES = json.load(fh)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[mock-manager] listening on http://{args.host}:{args.port}  rules={len(Handler.RULES)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

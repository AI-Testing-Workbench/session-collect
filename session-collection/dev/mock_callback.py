"""本地联调用的假回调服务：打印并留存收到的上报体。

    python dev/mock_callback.py --port 9999

* ``POST /report``  接收上报，回 ``{"ok": true}``
* ``GET  /received`` 查看历史上报（便于断言/联调）
* ``GET  /health``   存活检查
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RECEIVED: list[dict] = []
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/report":
            self._json({"ok": False, "error": "not found"}, 404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except ValueError:
            self._json({"ok": False, "error": "invalid json"}, 400)
            return

        with LOCK:
            RECEIVED.append(payload)

        print("\n===== 收到上报 =====")
        print(json.dumps(payload, ensure_ascii=False, indent=2)[:4000])
        print("====================\n", flush=True)
        self._json({"ok": True, "received": payload.get("count")})

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/received":
            with LOCK:
                self._json({"count": len(RECEIVED), "items": RECEIVED})
            return
        if self.path == "/health":
            self._json({"ok": True})
            return
        self._json({"ok": False}, 404)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[mock-callback] {fmt % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="假回调服务")
    parser.add_argument("--port", type=int, default=9999)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[mock-callback] listening on http://{args.host}:{args.port}/report")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()

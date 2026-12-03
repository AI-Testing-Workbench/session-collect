"""session-manage HTTP 服务：规则管理、采集数据入库与查询。

仅使用 Python 标准库；数据库访问由 db.Database 封装（SQLite / TDSQL）。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from config import Settings
from db import Database, dumps_json, now_str
from response import fail, ok

logger = logging.getLogger(__name__)

RULE_ID_RE = re.compile(r"^/api/v1/rules/([0-9a-zA-Z_-]{1,50})$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(slots=True)
class Runtime:
    settings: Settings
    db: Database


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y", "t"}:
        return True
    if text in {"0", "false", "no", "off", "n", "f", ""}:
        return False
    return default


def _int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _normalize_time(value: Any, field: str) -> str:
    if value is None or value == "":
        raise ApiError(400, "VALIDATION_ERROR", f"{field} 不能为空")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    raise ApiError(400, "VALIDATION_ERROR", f"{field} 时间格式非法: {value}")


def _rule_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "pattern": row["pattern"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
        "sandboxIds": row["sandbox_ids"],
        "scheduleIerval": int(row.get("schedule_iterval") or 0),
        "createdTime": row["created_time"],
        "updatedTime": row["updated_time"],
        "deleted": bool(row["deleted"]),
    }


def _collection_json(row: dict[str, Any]) -> dict[str, Any]:
    def load_json(key: str) -> Any:
        raw = row.get(key)
        if isinstance(raw, (list, dict)):
            return raw
        if not raw:
            return []
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return []

    return {
        "id": str(row["id"]),
        "sandboxId": row["sandbox_id"],
        "userId": row["user_id"],
        "sessionId": row["session_id"],
        "sessionTitle": row["session_title"],
        "ruleIds": load_json("rule_ids"),
        "ruleNames": load_json("rule_names"),
        "matchCoords": load_json("match_coords"),
        "createdTime": row["created_time"],
        "updatedTime": row["updated_time"],
    }


def _like_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "sandboxId": row["sandbox_id"],
        "userId": row["user_id"],
        "traceId": row["trace_id"],
        "sessionId": row["session_id"],
        "description": row["description"],
        "likeFlag": int(row["like_flag"]),
        "createdTime": row["created_time"],
    }


def _validate_like_payload(body: dict[str, Any]) -> dict[str, Any]:
    sandbox_id = str(body.get("sandboxId") or "").strip()
    user_id = str(body.get("userId") or "").strip()
    trace_id = str(body.get("traceId") or "").strip()
    session_id = str(body.get("sessionId") or "").strip()
    description = body.get("description")
    description = "" if description is None else str(description)
    if not trace_id:
        raise ApiError(400, "VALIDATION_ERROR", "traceId 必填")
    if len(trace_id) > 50:
        raise ApiError(400, "VALIDATION_ERROR", "traceId 长度不能超过 50")
    if len(sandbox_id) > 50:
        raise ApiError(400, "VALIDATION_ERROR", "sandboxId 长度不能超过 50")
    if len(user_id) > 50 or len(session_id) > 50 or len(description) > 1024:
        raise ApiError(400, "VALIDATION_ERROR", "userId/sessionId/description 长度超限")
    raw_flag = body.get("likeFlag")
    if isinstance(raw_flag, bool):
        raise ApiError(400, "VALIDATION_ERROR", "likeFlag 必须是 1（点赞）或 2（点踩）")
    try:
        like_flag = int(raw_flag)
    except (TypeError, ValueError):
        raise ApiError(400, "VALIDATION_ERROR", "likeFlag 必须是 1（点赞）或 2（点踩）") from None
    if like_flag not in (1, 2):
        raise ApiError(400, "VALIDATION_ERROR", "likeFlag 必须是 1（点赞）或 2（点踩）")
    return {
        "sandbox_id": sandbox_id,
        "user_id": user_id,
        "trace_id": trace_id,
        "session_id": session_id,
        "description": description,
        "like_flag": like_flag,
    }


def _validate_rule_payload(body: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if not partial or "name" in body:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise ApiError(400, "VALIDATION_ERROR", "name 必填且长度需为 1-128")
        result["name"] = name.strip()
    if not partial or "pattern" in body:
        pattern = body.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ApiError(400, "VALIDATION_ERROR", "pattern 必填且不能为空")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ApiError(400, "INVALID_REGEX", f"正则编译失败: {exc}") from exc
        result["pattern"] = pattern
    if "description" in body:
        description = body.get("description")
        if description is None:
            description = ""
        if not isinstance(description, str) or len(description) > 512:
            raise ApiError(400, "VALIDATION_ERROR", "description 长度不能超过 512")
        result["description"] = description
    elif not partial:
        result["description"] = ""
    if "enabled" in body:
        result["enabled"] = _bool(body["enabled"])
    elif not partial:
        result["enabled"] = True
    if "sandboxIds" in body:
        sandbox_ids = body["sandboxIds"]
        if sandbox_ids is None:
            sandbox_ids = ""
        if not isinstance(sandbox_ids, str) or len(sandbox_ids) > 1024:
            raise ApiError(400, "VALIDATION_ERROR", "sandboxIds 必须是长度不超过 1024 的字符串")
        result["sandbox_ids"] = sandbox_ids.strip()
    elif not partial:
        result["sandbox_ids"] = ""
    if "scheduleIerval" in body:
        raw = body["scheduleIerval"]
        if raw is None or raw == "":
            raw = 0
        if isinstance(raw, bool):
            raise ApiError(400, "VALIDATION_ERROR", "scheduleIerval 必须是整数秒")
        try:
            interval = int(raw)
        except (TypeError, ValueError):
            raise ApiError(400, "VALIDATION_ERROR", "scheduleIerval 必须是整数秒") from None
        if interval < 0 or interval > 86400:
            raise ApiError(400, "VALIDATION_ERROR", "scheduleIerval 需在 0-86400 秒之间（0=默认每小时）")
        result["schedule_iterval"] = interval
    elif not partial:
        result["schedule_iterval"] = 0
    return result


def _validate_collection_payload(body: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    sandbox_id = str(body.get("sandboxId") or "").strip()
    user_id = str(body.get("userId") or "").strip()
    if not sandbox_id:
        raise ApiError(400, "VALIDATION_ERROR", "sandboxId 必填")
    if not user_id:
        raise ApiError(400, "VALIDATION_ERROR", "userId 必填")
    raw_rows = body.get("collections")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ApiError(400, "VALIDATION_ERROR", "collections 必须是非空数组")

    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_rows):
        if not isinstance(raw, dict):
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}] 必须是对象")
        session_id = str(raw.get("sessionId") or "").strip()
        if not session_id:
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}].sessionId 必填")
        rule_ids = raw.get("ruleIds")
        rule_names = raw.get("ruleNames")
        match_coords = raw.get("matchCoords")
        if not isinstance(rule_ids, list) or not all(isinstance(x, str) and x for x in rule_ids):
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}].ruleIds 必须是字符串数组")
        if not isinstance(rule_names, list) or not all(isinstance(x, str) for x in rule_names):
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}].ruleNames 必须是字符串数组")
        if len(rule_ids) != len(rule_names):
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}] ruleIds/ruleNames 长度不一致")
        if not isinstance(match_coords, list):
            raise ApiError(400, "VALIDATION_ERROR", f"collections[{index}].matchCoords 必须是数组")
        collected_at = raw.get("collectedAt")
        rows.append(
            {
                "sessionId": session_id,
                "sessionTitle": str(raw.get("sessionTitle") or ""),
                "ruleIds": rule_ids,
                "ruleNames": rule_names,
                "matchCoords": match_coords,
                "collectedAt": _normalize_time(collected_at, f"collections[{index}].collectedAt")
                if collected_at not in (None, "")
                else now_str(),
            }
        )
    return sandbox_id, user_id, rows


class Handler(BaseHTTPRequestHandler):
    server_version = "session-manage/1.0"

    @property
    def runtime(self) -> Runtime:
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------ #
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    # ------------------------------------------------------------------ #
    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if method == "GET" and path == "/health":
                return self._health()
            if method == "GET" and path == "/api/v1/rules":
                return self._list_rules(query)
            if method == "POST" and path == "/api/v1/rules":
                return self._create_rule()
            if method == "PUT" and RULE_ID_RE.match(path):
                return self._update_rule(RULE_ID_RE.match(path).group(1))  # type: ignore[union-attr]
            if method == "DELETE" and RULE_ID_RE.match(path):
                return self._delete_rule(RULE_ID_RE.match(path).group(1))  # type: ignore[union-attr]
            if method == "POST" and path == "/api/v1/collections":
                return self._write_collections()
            if method == "GET" and path == "/api/v1/collections":
                return self._list_collections(query)
            if method == "POST" and path == "/api/v1/message/like":
                return self._create_like()
            if method == "DELETE" and path == "/api/v1/message/like":
                return self._delete_like(query)
            if method == "GET" and path == "/api/v1/message/like":
                return self._get_like(query)
            if method == "GET" and path == "/":
                return self._index_page()
            raise ApiError(404, "NOT_FOUND", f"未知接口: {method} {path}")
        except ApiError as exc:
            self._send_json(exc.status, fail(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001
            logger.exception("处理请求失败: %s %s", method, path)
            self._send_json(500, fail("INTERNAL_ERROR", str(exc)))

    # ------------------------------------------------------------------ #
    def _health(self) -> None:
        rules, collections = self.runtime.db.collection_counts()
        self._send_json(
            200,
            ok(
                {
                    "status": "ok" if self.runtime.db.db_ok() else "error",
                    "db": {"driver": self.runtime.settings.db_driver, "ok": self.runtime.db.db_ok()},
                    "rules": rules,
                    "collections": collections,
                    "time": now_str(),
                }
            ),
        )

    def _list_rules(self, query: dict[str, list[str]]) -> None:
        rows = self.runtime.db.list_rules(
            enabled_only=_bool(_first(query, "enabledOnly"), False),
            include_deleted=_bool(_first(query, "includeDeleted"), False),
        )
        self._send_json(200, ok({"total": len(rows), "rules": [_rule_json(row) for row in rows]}))

    def _create_rule(self) -> None:
        payload = _validate_rule_payload(self._read_json())
        self._send_json(201, ok(_rule_json(self.runtime.db.create_rule(payload))))

    def _update_rule(self, rule_id: str) -> None:
        payload = _validate_rule_payload(self._read_json(), partial=True)
        row = self.runtime.db.update_rule(rule_id, payload)
        if row is None:
            raise ApiError(404, "NOT_FOUND", f"规则 {rule_id} 不存在")
        self._send_json(200, ok(_rule_json(row)))

    def _delete_rule(self, rule_id: str) -> None:
        row = self.runtime.db.delete_rule(rule_id)
        if row is None:
            raise ApiError(404, "NOT_FOUND", f"规则 {rule_id} 不存在")
        self._send_json(200, ok({"id": rule_id, "deleted": True, "updatedTime": row["updated_time"]}))

    # 点赞 / 点踩：统一走 {returnCode, errorMsg, body}；body 直接是 like 对象（无记录为 null），
    # 成功/失败只由 returnCode 表达，不再塞 changed / message / exists / deleted 等状态字段。
    def _create_like(self) -> None:
        try:
            payload = _validate_like_payload(self._read_json())
        except ApiError as exc:
            return self._send_json(exc.status, fail(exc.code, exc.message))
        row = self.runtime.db.create_like(**payload)
        if row is None:
            return self._send_json(500, fail("WRITE_FAILED", "点赞记录写入失败"))
        self._send_json(200, ok(_like_json(row)))

    def _delete_like(self, query: dict[str, list[str]]) -> None:
        trace_id = (_first(query, "traceId") or "").strip()
        if not trace_id:
            return self._send_json(400, fail("VALIDATION_ERROR", "traceId 必填"))
        self.runtime.db.delete_like(trace_id)
        self._send_json(200, ok(None))

    def _get_like(self, query: dict[str, list[str]]) -> None:
        trace_id = (_first(query, "traceId") or "").strip()
        if not trace_id:
            return self._send_json(400, fail("VALIDATION_ERROR", "traceId 必填"))
        row = self.runtime.db.get_like(trace_id)
        self._send_json(200, ok(_like_json(row) if row else None))

    def _write_collections(self) -> None:
        sandbox_id, user_id, rows = _validate_collection_payload(self._read_json())
        inserted, updated, failed, failures = self.runtime.db.upsert_collections(
            sandbox_id=sandbox_id, user_id=user_id, rows=rows
        )
        self._send_json(
            200,
            ok(
                {
                    "accepted": len(rows),
                    "inserted": inserted,
                    "updated": updated,
                    "failed": failed,
                    "failures": failures,
                }
            ),
        )

    def _list_collections(self, query: dict[str, list[str]]) -> None:
        start = _first(query, "startTime")
        end = _first(query, "endTime")
        total, rows = self.runtime.db.list_collections(
            sandbox_id=_first(query, "sandboxId"),
            session_id=_first(query, "sessionId"),
            rule_id=_first(query, "ruleId"),
            start_time=_normalize_time(start, "startTime") if start else None,
            end_time=_normalize_time(end, "endTime") if end else None,
            limit=min(max(1, _int(_first(query, "limit"), 50) or 50), 200),
            offset=max(0, _int(_first(query, "offset"), 0) or 0),
        )
        self._send_json(
            200,
            ok(
                {
                    "total": total,
                    "limit": min(max(1, _int(_first(query, "limit"), 50) or 50), 200),
                    "offset": max(0, _int(_first(query, "offset"), 0) or 0),
                    "collections": [_collection_json(row) for row in rows],
                }
            ),
        )

    def _index_page(self) -> None:
        page = Path(__file__).resolve().parent / "static" / "index.html"
        if not page.is_file():
            raise ApiError(404, "NOT_FOUND", "管理页不存在")
        content = page.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    # ------------------------------------------------------------------ #
    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        length = int(raw_length) if raw_length and raw_length.isdigit() else 0
        body = self.rfile.read(length) if length else b""
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, "VALIDATION_ERROR", "请求体不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "VALIDATION_ERROR", "请求体必须是 JSON 对象")
        return data

    def _send_json(self, status: int, payload: Any) -> None:
        # 兜底：DB 层已规范化 datetime/Decimal，这里再兜一层避免任何遗漏类型导致 500
        content = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def _first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def create_server(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    settings = settings or Settings.from_env()
    runtime = Runtime(settings=settings, db=db or Database(settings))
    server = ThreadingHTTPServer((host or settings.service_host, port if port is not None else settings.service_port), Handler)
    server.runtime = runtime  # type: ignore[attr-defined]
    return server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析启动参数；命令行参数会覆盖配置文件与环境变量。"""
    parser = argparse.ArgumentParser(description="session-manage 采集规则管理与数据入库服务")
    parser.add_argument("--config", metavar="PATH", help="配置文件路径（默认同目录 config.ini）")
    parser.add_argument("--sqlite", action="store_true", help="以 SQLite 启动，等价于 --driver sqlite")
    parser.add_argument("--driver", choices=("sqlite", "tdsql"), help="覆盖配置中的数据库驱动")
    parser.add_argument("--sqlite-path", metavar="PATH", help="覆盖 SQLite 数据库文件路径")
    parser.add_argument("--host", help="覆盖监听地址")
    parser.add_argument("--port", type=int, help="覆盖监听端口")
    args = parser.parse_args(argv)
    if args.sqlite and args.driver not in (None, "sqlite"):
        parser.error("--sqlite 与 --driver tdsql 不能同时使用")
    return args


def cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    """把命令行参数转成配置键（环境变量名）覆盖字典。"""
    overrides: dict[str, Any] = {}
    if args.sqlite or args.driver:
        overrides["DB_DRIVER"] = "sqlite" if args.sqlite else args.driver
    if args.sqlite_path:
        overrides["SQLITE_PATH"] = args.sqlite_path
    if args.host:
        overrides["SERVICE_HOST"] = args.host
    if args.port is not None:
        overrides["SERVICE_PORT"] = str(args.port)
    return overrides


def run(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
    args = parse_args(argv)
    try:
        settings = Settings.from_env(config_path=args.config, overrides=cli_overrides(args))
        logger.info("配置加载: %s；数据库驱动: %s", settings.config_path, settings.db_driver)
        server = create_server(settings)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    logger.info("session-manage 启动: http://%s:%s", settings.service_host, settings.service_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run()

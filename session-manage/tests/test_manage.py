"""session-manage 接口与数据访问测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import cli_overrides, create_server, parse_args  # noqa: E402
from config import Settings  # noqa: E402
from db import Database  # noqa: E402


class ManageTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        settings = Settings(
            service_host="127.0.0.1",
            service_port=0,
            db_driver="sqlite",
            sqlite_path=Path(self.tmp.name) / "manage.db",
        )
        self.server = create_server(settings, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.server.runtime.db.close()  # type: ignore[attr-defined]
        self.tmp.cleanup()

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health(self) -> None:
        status, data = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["body"]["status"], "ok")
        self.assertEqual(data["body"]["db"]["driver"], "sqlite")
        self.assertEqual(data["body"]["rules"], 0)
        self.assertEqual(data["body"]["collections"], 0)

    def test_rule_crud(self) -> None:
        status, created = self.request("POST", "/api/v1/rules", {"name": "异常", "pattern": "Traceback"})
        self.assertEqual(status, 201)
        self.assertEqual(created["body"]["name"], "异常")
        self.assertTrue(created["body"]["enabled"])
        self.assertFalse(created["body"]["deleted"])
        rule_id = created["body"]["id"]
        self.assertEqual(len(rule_id), 32)
        self.assertRegex(rule_id, r"^[0-9a-f]{32}$")

        status, invalid = self.request("POST", "/api/v1/rules", {"name": "bad", "pattern": "([a-z"})
        self.assertEqual(status, 400)
        self.assertEqual(invalid["returnCode"], "BEE0004")

        status, updated = self.request("PUT", f"/api/v1/rules/{rule_id}", {"enabled": False, "description": "停用"})
        self.assertEqual(status, 200)
        self.assertFalse(updated["body"]["enabled"])
        self.assertEqual(updated["body"]["description"], "停用")

        status, rules = self.request("GET", "/api/v1/rules?enabledOnly=true")
        self.assertEqual(status, 200)
        self.assertEqual(rules["body"]["total"], 0)

        status, deleted = self.request("DELETE", f"/api/v1/rules/{rule_id}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["body"]["deleted"])

        status, rules = self.request("GET", "/api/v1/rules")
        self.assertEqual(rules["body"]["total"], 0)
        status, rules = self.request("GET", "/api/v1/rules?includeDeleted=true")
        self.assertEqual(rules["body"]["total"], 1)
        self.assertTrue(rules["body"]["rules"][0]["deleted"])

    def test_rule_schedule_interval(self) -> None:
        status, created = self.request(
            "POST",
            "/api/v1/rules",
            {"name": "高频", "pattern": "python", "sandboxIds": "sb-1", "scheduleIerval": 60},
        )
        self.assertEqual(status, 201)
        self.assertEqual(created["body"]["scheduleIerval"], 60)
        rule_id = created["body"]["id"]

        status, plain = self.request("POST", "/api/v1/rules", {"name": "默认", "pattern": "x"})
        self.assertEqual(plain["body"]["scheduleIerval"], 0)

        status, updated = self.request(
            "PUT", f"/api/v1/rules/{rule_id}", {"scheduleIerval": 300}
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["body"]["scheduleIerval"], 300)

        for bad in (-1, 86401, "abc", True):
            status, err = self.request(
                "POST",
                "/api/v1/rules",
                {"name": "bad", "pattern": "x", "scheduleIerval": bad},
            )
            self.assertEqual(status, 400, bad)
            self.assertEqual(err["returnCode"], "BEE0002")

    def test_collections_upsert_and_query(self) -> None:
        payload = {
            "sandboxId": "sb-1",
            "userId": "u-1",
            "collections": [
                {
                    "sessionId": "ses_1",
                    "sessionTitle": "标题",
                    "ruleIds": ["r_12", "r_15"],
                    "ruleNames": ["异常", "超时"],
                    "matchCoords": [{"ruleId": "r_12", "coords": [{"field": "part.text", "start": 1, "end": 5}]}],
                    "collectedAt": 1795573597645,
                }
            ],
        }
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        self.assertEqual((result["body"]["inserted"], result["body"]["updated"], result["body"]["failed"]), (1, 0, 0))

        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        self.assertEqual((result["body"]["inserted"], result["body"]["updated"], result["body"]["failed"]), (0, 1, 0))

        status, listing = self.request("GET", "/api/v1/collections?ruleId=r_15&sandboxId=sb-1")
        self.assertEqual(status, 200)
        self.assertEqual(listing["body"]["total"], 1)
        row = listing["body"]["collections"][0]
        self.assertEqual(len(row["id"]), 32)
        self.assertEqual(row["ruleIds"], ["r_12", "r_15"])
        self.assertEqual(row["ruleNames"], ["异常", "超时"])
        self.assertEqual(row["matchCoords"][0]["ruleId"], "r_12")
        self.assertEqual(row["userId"], "u-1")

        status, listing = self.request("GET", "/api/v1/collections?ruleId=r_99")
        self.assertEqual(status, 200)
        self.assertEqual(listing["body"]["total"], 0)

    def test_validation(self) -> None:
        status, data = self.request("POST", "/api/v1/collections", {"sandboxId": "sb"})
        self.assertEqual(status, 400)
        self.assertEqual(data["returnCode"], "BEE0002")
        status, data = self.request("GET", "/api/v1/collections?startTime=bad")
        self.assertEqual(status, 400)
        status, data = self.request("GET", "/not-found")
        self.assertEqual(status, 404)

    def test_index_page(self) -> None:
        req = urllib.request.Request(self.base + "/")
        with urllib.request.urlopen(req, timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn("采集规则管理", html)


CONFIG_ENV_KEYS = (
    "SERVICE_HOST",
    "SERVICE_PORT",
    "LOG_LEVEL",
    "DB_DRIVER",
    "SQLITE_PATH",
    "TDSQL_HOST",
    "TDSQL_PORT",
    "TDSQL_USER",
    "TDSQL_PASSWORD",
    "TDSQL_DATABASE",
    "TDSQL_CHARSET",
    "TDSQL_SSL",
    "DB_POOL_SIZE",
    "MANAGE_CONFIG",
)


class ManageConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "config.ini"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _load(self, *, overrides: dict | None = None) -> Settings:
        # 用空串中和外部注入的环境变量，按优先级由配置文件/覆盖值决定
        with patch.dict(os.environ, {key: "" for key in CONFIG_ENV_KEYS}, clear=False):
            return Settings.from_env(dotenv=None, config_path=self.cfg, overrides=overrides)

    def test_default_driver_is_tdsql(self) -> None:
        settings = self._load()
        self.assertEqual(settings.db_driver, "tdsql")
        self.assertEqual(settings.service_port, 8091)
        self.assertEqual(settings.tdsql_port, 3306)

    def test_config_file_values(self) -> None:
        sqlite_path = Path(self.tmp.name) / "local.db"
        self.cfg.write_text(
            "[server]\nport = 9100\n"
            "[database]\ndriver = sqlite\nsqlite_path = "
            + str(sqlite_path)
            + "\nhost = tdsql.example.com\nuser = app\ndatabase = manage\n",
            encoding="utf-8",
        )
        settings = self._load()
        self.assertEqual(settings.db_driver, "sqlite")
        self.assertEqual(settings.service_port, 9100)
        self.assertEqual(settings.sqlite_path, sqlite_path)
        self.assertEqual(settings.tdsql_host, "tdsql.example.com")

    def test_env_overrides_config_file(self) -> None:
        self.cfg.write_text("[database]\ndriver = tdsql\nport = 3307\n", encoding="utf-8")
        with patch.dict(
            os.environ,
            {**{key: "" for key in CONFIG_ENV_KEYS}, "DB_DRIVER": "sqlite", "TDSQL_PORT": "4400"},
            clear=False,
        ):
            settings = Settings.from_env(dotenv=None, config_path=self.cfg)
        self.assertEqual(settings.db_driver, "sqlite")
        self.assertEqual(settings.tdsql_port, 4400)

    def test_cli_overrides_win(self) -> None:
        self.cfg.write_text(
            "[server]\nport = 9100\n[database]\ndriver = tdsql\n", encoding="utf-8"
        )
        settings = self._load(overrides={"DB_DRIVER": "sqlite", "SERVICE_PORT": "9200"})
        self.assertEqual(settings.db_driver, "sqlite")
        self.assertEqual(settings.service_port, 9200)

    def test_sqlite_flag(self) -> None:
        args = parse_args(["--sqlite", "--sqlite-path", str(Path(self.tmp.name) / "cli.db")])
        overrides = cli_overrides(args)
        self.assertEqual(overrides["DB_DRIVER"], "sqlite")
        settings = self._load(overrides=overrides)
        self.assertEqual(settings.db_driver, "sqlite")
        self.assertEqual(settings.sqlite_path, Path(self.tmp.name) / "cli.db")

    def test_tdsql_missing_config_fails_fast(self) -> None:
        settings = self._load()
        with self.assertRaises(RuntimeError) as ctx:
            Database(settings)
        self.assertIn("TDSQL 配置缺失", str(ctx.exception))


class LikeApiTestCase(ManageTestCase):
    """点赞 / 点踩接口：幂等、traceId 唯一、取消即删除、统一响应结构。"""

    def _like(self, trace_id: str, flag: int, *, user: str = "u-1", session: str = "ses_1"):
        return self.request(
            "POST",
            "/api/v1/message/like",
            {
                "userId": user,
                "traceId": trace_id,
                "sessionId": session,
                "description": "测试",
                "likeFlag": flag,
            },
        )

    def test_like_create_idempotent_and_switch(self) -> None:
        status, data = self._like("trace_a", 1)
        self.assertEqual(status, 200)
        self.assertEqual(data["returnCode"], "SUC0000")
        self.assertEqual(data["errorMsg"], None)
        like_id = data["body"]["id"]
        self.assertEqual(len(like_id), 32)
        self.assertEqual(data["body"]["likeFlag"], 1)
        self.assertEqual(
            set(data["body"]),
            {"id", "userId", "traceId", "sessionId", "description", "likeFlag", "createdTime"},
        )

        # 同 traceId 再点同一个赞 -> 不修改数据，body 仍是 like 对象本身
        status, data = self._like("trace_a", 1, user="u-2", session="ses_2")
        self.assertEqual(status, 200)
        self.assertEqual(data["returnCode"], "SUC0000")
        self.assertEqual(data["body"]["userId"], "u-1")
        self.assertEqual(data["body"]["sessionId"], "ses_1")
        self.assertEqual(data["body"]["id"], like_id)

        # 同 traceId 改为点踩 -> 更新同一条
        status, data = self._like("trace_a", 2)
        self.assertEqual(status, 200)
        self.assertEqual(data["body"]["likeFlag"], 2)
        self.assertEqual(data["body"]["id"], like_id)

        status, query = self.request("GET", "/api/v1/message/like?traceId=trace_a")
        self.assertEqual(status, 200)
        self.assertEqual(query["body"]["likeFlag"], 2)
        self.assertEqual(query["body"]["id"], like_id)

    def test_like_cancel_deletes_record(self) -> None:
        self._like("trace_b", 1)
        status, data = self.request("DELETE", "/api/v1/message/like?traceId=trace_b")
        self.assertEqual(status, 200)
        self.assertEqual(data["returnCode"], "SUC0000")
        self.assertIsNone(data["body"])
        status, query = self.request("GET", "/api/v1/message/like?traceId=trace_b")
        self.assertEqual(status, 200)
        self.assertIsNone(query["body"])
        status, data = self.request("DELETE", "/api/v1/message/like?traceId=trace_b")
        self.assertEqual(status, 200)
        self.assertIsNone(data["body"])

    def test_like_validation_returns_error_message(self) -> None:
        for body in ({"likeFlag": 1}, {"traceId": "t", "likeFlag": 3}, {"traceId": "t", "likeFlag": True}):
            status, data = self.request("POST", "/api/v1/message/like", body)
            self.assertEqual(status, 400)
            self.assertEqual(data["returnCode"], "BEE0002")
            self.assertTrue(data["errorMsg"])
            self.assertIsNone(data["body"])
        status, data = self.request("DELETE", "/api/v1/message/like")
        self.assertEqual(status, 400)
        self.assertIn("traceId", data["errorMsg"])


class TdsqlJsonTestCase(ManageTestCase):
    """TDSQL(pymysql) 返回 datetime/Decimal 时接口仍能正常序列化。"""

    def test_normalize_row_types(self) -> None:
        from datetime import date, datetime
        from decimal import Decimal

        from db import normalize_row

        row = normalize_row(
            {
                "dt": datetime(2026, 11, 27, 11, 54, 58),
                "d": date(2026, 11, 27),
                "dec": Decimal("1.25"),
                "raw": b"abc",
                "n": 7,
            }
        )
        self.assertEqual(row["dt"], "2026-11-27 11:54:58")
        self.assertEqual(row["d"], "2026-11-27")
        self.assertEqual(row["dec"], "1.25")
        self.assertEqual(row["raw"], "abc")
        self.assertEqual(row["n"], 7)
        json.dumps(row)  # 不再抛 TypeError

    def test_create_rule_with_datetime_row(self) -> None:
        from datetime import datetime

        fake = {
            "id": "00025269a153e0eabe6258996892082d",
            "name": "python字符串匹配",
            "pattern": "python",
            "description": "python字符串匹配",
            "enabled": 1,
            "sandbox_ids": "",
            "created_time": datetime(2026, 11, 27, 11, 54, 58),
            "updated_time": datetime(2026, 11, 27, 11, 54, 58),
            "deleted": 0,
        }
        with patch.object(self.server.runtime.db, "get_rule", return_value=fake):
            status, data = self.request(
                "POST",
                "/api/v1/rules",
                {
                    "name": "python字符串匹配",
                    "pattern": "python",
                    "description": "python字符串匹配",
                    "enabled": True,
                    "sandboxIds": "",
                },
            )
        self.assertEqual(status, 201)
        self.assertEqual(data["returnCode"], "SUC0000")
        self.assertEqual(data["body"]["createdTime"], "2026-11-27 11:54:58")
        self.assertEqual(data["body"]["updatedTime"], "2026-11-27 11:54:58")


if __name__ == "__main__":
    unittest.main()

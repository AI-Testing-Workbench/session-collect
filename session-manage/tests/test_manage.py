"""session-manage 接口与数据访问测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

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
        self.assertEqual(row["status"], "pending")

        status, listing = self.request("GET", "/api/v1/collections?ruleId=r_99")
        self.assertEqual(status, 200)
        self.assertEqual(listing["body"]["total"], 0)

    def test_collection_review_status(self) -> None:
        payload = {
            "sandboxId": "sb-1",
            "userId": "u-1",
            "collections": [
                {
                    "sessionId": "ses_1",
                    "sessionTitle": "标题",
                    "ruleIds": ["r_12"],
                    "ruleNames": ["异常"],
                    "matchCoords": [],
                }
            ],
        }
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        status, listing = self.request("GET", "/api/v1/collections?status=pending")
        self.assertEqual(listing["body"]["total"], 1)
        row = listing["body"]["collections"][0]
        self.assertEqual(row["status"], "pending")
        cid = row["id"]

        status, reviewed = self.request("POST", f"/api/v1/collections/{cid}/review", {"action": "approve"})
        self.assertEqual(status, 200)
        self.assertEqual(reviewed["body"]["status"], "active")

        status, listing = self.request("GET", "/api/v1/collections?status=pending")
        self.assertEqual(listing["body"]["total"], 0)
        status, listing = self.request("GET", "/api/v1/collections?status=active")
        self.assertEqual(listing["body"]["total"], 1)

        # 重扫（upsert）不覆盖审核状态
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        status, listing = self.request("GET", "/api/v1/collections?status=active")
        self.assertEqual(listing["body"]["total"], 1)
        self.assertEqual(listing["body"]["collections"][0]["status"], "active")

        status, reviewed = self.request("POST", f"/api/v1/collections/{cid}/review", {"action": "reject"})
        self.assertEqual(status, 200)
        self.assertEqual(reviewed["body"]["status"], "rejected")
        status, listing = self.request("GET", "/api/v1/collections?status=pending")
        self.assertEqual(listing["body"]["total"], 0)
        status, listing = self.request("GET", "/api/v1/collections?status=active")
        self.assertEqual(listing["body"]["total"], 0)

        status, data = self.request("GET", "/api/v1/collections?status=bogus")
        self.assertEqual(status, 400)
        self.assertEqual(data["returnCode"], "BEE0002")
        status, data = self.request("POST", f"/api/v1/collections/{cid}/review", {"action": "noop"})
        self.assertEqual(status, 400)
        self.assertEqual(data["returnCode"], "BEE0002")
        status, data = self.request("POST", "/api/v1/collections/missingid/review", {"action": "approve"})
        self.assertEqual(status, 404)
        self.assertEqual(data["returnCode"], "BEE0003")

    def test_collections_accepts_long_rule_ids(self) -> None:
        # rule_ids 扩到 varchar(2000)：40 个 32 位 id 的 JSON 数组长度约 1360，旧 512 存不下
        rule_ids = [f"{i:032x}" for i in range(40)]
        payload = {
            "sandboxId": "sb-long",
            "userId": "u-long",
            "collections": [
                {
                    "sessionId": "ses_long",
                    "ruleIds": rule_ids,
                    "ruleNames": [f"rule-{i}" for i in range(40)],
                    "matchCoords": [],
                    "collectedAt": 1795573597645,
                }
            ],
        }
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        self.assertEqual((result["body"]["inserted"], result["body"]["failed"]), (1, 0))
        status, listing = self.request("GET", "/api/v1/collections?sessionId=ses_long&sandboxId=sb-long")
        self.assertEqual(status, 200)
        self.assertEqual(listing["body"]["collections"][0]["ruleIds"], rule_ids)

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

    def _like(
        self,
        trace_id: str,
        flag: int,
        *,
        user: str = "u-1",
        session: str = "ses_1",
        sandbox: str = "sb-1",
    ):
        return self.request(
            "POST",
            "/api/v1/message/like",
            {
                "sandboxId": sandbox,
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
        self.assertEqual(data["body"]["sandboxId"], "sb-1")
        self.assertEqual(
            set(data["body"]),
            {
                "id",
                "sandboxId",
                "userId",
                "traceId",
                "sessionId",
                "description",
                "likeFlag",
                "createdTime",
            },
        )

        # 同 traceId 再点同一个赞 -> 不修改数据，body 仍是 like 对象本身
        status, data = self._like("trace_a", 1, user="u-2", session="ses_2", sandbox="sb-2")
        self.assertEqual(status, 200)
        self.assertEqual(data["returnCode"], "SUC0000")
        self.assertEqual(data["body"]["userId"], "u-1")
        self.assertEqual(data["body"]["sessionId"], "ses_1")
        self.assertEqual(data["body"]["sandboxId"], "sb-1")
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
        for body in (
            {"likeFlag": 1},
            {"traceId": "t", "likeFlag": 3},
            {"traceId": "t", "likeFlag": True},
            {"traceId": "t", "likeFlag": 1, "sandboxId": "x" * 51},
            {"traceId": "t" * 51, "likeFlag": 1},
            {"traceId": "t", "likeFlag": 1, "userId": "u" * 51},
            {"traceId": "t", "likeFlag": 1, "sessionId": "s" * 51},
        ):
            status, data = self.request("POST", "/api/v1/message/like", body)
            self.assertEqual(status, 400)
            self.assertEqual(data["returnCode"], "BEE0002")
            self.assertTrue(data["errorMsg"])
            self.assertIsNone(data["body"])
        status, data = self.request("DELETE", "/api/v1/message/like")
        self.assertEqual(status, 400)
        self.assertIn("traceId", data["errorMsg"])

    def test_rule_run_and_ack(self) -> None:
        status, created = self.request(
            "POST",
            "/api/v1/rules",
            {"name": "立即执行", "pattern": "x", "sandboxIds": "sb-1", "runNow": True},
        )
        self.assertEqual(status, 201)
        rule = created["body"]
        self.assertTrue(rule["runRequestedTime"])
        self.assertEqual(rule["lastRunStatus"], "")
        rule_id = rule["id"]

        status, rules = self.request("GET", "/api/v1/rules?enabledOnly=true")
        self.assertEqual(status, 200)
        self.assertTrue(rules["body"]["version"])
        self.assertTrue(rules["body"]["rules"][0]["runRequestedTime"])

        status, acked = self.request(
            "POST",
            f"/api/v1/rules/{rule_id}/run/ack",
            {
                "sandboxId": "sb-1",
                "runRequestedTime": rule["runRequestedTime"],
                "status": "done",
                "stats": {"scanned": 3, "sessionsHit": 1},
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(acked["body"]["lastRunStatus"], "done")
        self.assertEqual(acked["body"]["lastRunSandboxId"], "sb-1")
        self.assertEqual(acked["body"]["lastRunStats"]["stats"]["scanned"], 3)
        self.assertEqual(acked["body"]["lastRunStats"]["runRequestedTime"], rule["runRequestedTime"])

        status, ran = self.request("POST", f"/api/v1/rules/{rule_id}/run")
        self.assertEqual(status, 200)
        self.assertEqual(ran["body"]["id"], rule_id)
        self.assertNotEqual(ran["body"]["runRequestedTime"], rule["runRequestedTime"])

        status, data = self.request("POST", "/api/v1/rules/missing/run")
        self.assertEqual(status, 404)
        status, data = self.request("POST", f"/api/v1/rules/{rule_id}/run/ack", {"status": "bogus"})
        self.assertEqual(status, 400)

        status, created = self.request(
            "POST",
            "/api/v1/rules",
            {"name": "停用不执行", "pattern": "x", "enabled": False, "runNow": True},
        )
        self.assertEqual(status, 201)
        self.assertEqual(created["body"]["runRequestedTime"], "")
        status, data = self.request("POST", f"/api/v1/rules/{created['body']['id']}/run")
        self.assertEqual(status, 400)

    def test_rules_long_poll_wakes_on_change(self) -> None:
        status, rules = self.request("GET", "/api/v1/rules")
        self.assertEqual(status, 200)
        version = rules["body"]["version"]
        result: dict[str, tuple[int, dict]] = {}

        def poll() -> None:
            result["value"] = self.request(
                "GET", f"/api/v1/rules?enabledOnly=true&wait=5&version={quote(version, safe='')}"
            )

        started = time.monotonic()
        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.request("POST", "/api/v1/rules", {"name": "唤醒", "pattern": "x"})
        thread.join(timeout=6)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.5)
        self.assertEqual(result["value"][0], 200)
        self.assertEqual(result["value"][1]["body"]["total"], 1)


    def test_scan_session_queued_and_acked(self) -> None:
        status, created = self.request("POST", "/api/v1/scans", {"sandboxId": "sb-1", "sessionId": "ses_1"})
        self.assertEqual(status, 201)
        row = created["body"]
        self.assertEqual(row["sandboxId"], "sb-1")
        self.assertEqual(row["sessionId"], "ses_1")
        self.assertEqual(row["status"], "queued")
        self.assertTrue(row["requestedTime"])
        scan_id = row["id"]

        status, listing = self.request("GET", "/api/v1/rules")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["body"]["scans"]), 1)
        self.assertEqual(listing["body"]["scans"][0]["id"], scan_id)
        self.assertEqual(listing["body"]["scans"][0]["sessionId"], "ses_1")
        version = listing["body"]["version"]

        status, acked = self.request(
            "POST",
            f"/api/v1/scans/{scan_id}/ack",
            {"sandboxId": "sb-1", "status": "done", "stats": {"messages": 2}, "collectionId": "c1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(acked["body"]["status"], "done")
        self.assertEqual(acked["body"]["collectionId"], "c1")
        self.assertEqual(acked["body"]["stats"]["messages"], 2)

        status, listing = self.request("GET", "/api/v1/rules")
        self.assertEqual(listing["body"]["scans"], [])
        self.assertNotEqual(listing["body"]["version"], version)

    def test_scan_wakes_rules_long_poll(self) -> None:
        status, rules = self.request("GET", "/api/v1/rules")
        version = rules["body"]["version"]
        result: dict[str, tuple[int, dict]] = {}

        def poll() -> None:
            result["value"] = self.request(
                "GET", f"/api/v1/rules?enabledOnly=true&wait=5&version={quote(version, safe='')}"
            )

        started = time.monotonic()
        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.request("POST", "/api/v1/scans", {"sandboxId": "sb-1", "sessionId": "ses_wake"})
        thread.join(timeout=6)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.5)
        self.assertEqual(result["value"][0], 200)
        self.assertEqual(len(result["value"][1]["body"]["scans"]), 1)

    def test_scan_requires_ids(self) -> None:
        status, err = self.request("POST", "/api/v1/scans", {"sandboxId": "sb-1"})
        self.assertEqual(status, 400)
        self.assertEqual(err["returnCode"], "BEE0002")
        status, err = self.request("POST", "/api/v1/scans", {"sessionId": "ses_1"})
        self.assertEqual(status, 400)
        self.assertEqual(err["returnCode"], "BEE0002")

    def test_session_rule_shares_rule_table(self) -> None:
        status, err = self.request(
            "POST",
            "/api/v1/rules",
            {"name": "导入", "sessionId": "ses_1", "sandboxIds": "sb-1,sb-2"},
        )
        self.assertEqual(status, 400)
        status, err = self.request(
            "POST",
            "/api/v1/rules",
            {"name": "导入", "sessionId": "ses_1"},
        )
        self.assertEqual(status, 400)

        status, created = self.request(
            "POST",
            "/api/v1/rules",
            {
                "name": "导入会话",
                "sessionId": "ses_rule",
                "sandboxIds": "sb-1",
                "runNow": True,
            },
        )
        self.assertEqual(status, 201)
        rule = created["body"]
        self.assertEqual(rule["sessionId"], "ses_rule")
        self.assertEqual(rule["sandboxIds"], "sb-1")
        self.assertEqual(rule["pattern"], "(?!)")
        self.assertEqual(rule["scheduleIerval"], 0)
        self.assertEqual(rule["lastRunStatus"], "queued")

        status, listing = self.request("GET", "/api/v1/rules")
        self.assertEqual(status, 200)
        self.assertEqual(listing["body"]["total"], 1)
        self.assertEqual(listing["body"]["rules"][0]["sessionId"], "ses_rule")
        self.assertEqual(len(listing["body"]["scans"]), 1)
        self.assertEqual(listing["body"]["scans"][0]["sessionId"], "ses_rule")
        self.assertEqual(listing["body"]["scans"][0]["ruleId"], rule["id"])

        scan_id = listing["body"]["scans"][0]["id"]
        status, acked = self.request(
            "POST",
            f"/api/v1/scans/{scan_id}/ack",
            {"sandboxId": "sb-1", "status": "done", "stats": {"messages": 3}, "collectionId": "c1"},
        )
        self.assertEqual(status, 200)
        status, rules = self.request("GET", "/api/v1/rules")
        self.assertEqual(rules["body"]["scans"], [])
        row = rules["body"]["rules"][0]
        self.assertEqual(row["lastRunStatus"], "done")
        self.assertEqual(row["lastRunSandboxId"], "sb-1")
        self.assertEqual(row["lastRunStats"]["stats"]["messages"], 3)

        status, ran = self.request("POST", f"/api/v1/rules/{rule['id']}/run")
        self.assertEqual(status, 200)
        self.assertEqual(ran["body"]["lastRunStatus"], "queued")
        status, listing = self.request("GET", "/api/v1/rules")
        self.assertEqual(len(listing["body"]["scans"]), 1)

    def test_scan_get_after_ack(self) -> None:
        status, created = self.request("POST", "/api/v1/scans", {"sandboxId": "sb-1", "sessionId": "ses_1"})
        self.assertEqual(status, 201)
        scan_id = created["body"]["id"]
        status, row = self.request("GET", f"/api/v1/scans/{scan_id}")
        self.assertEqual(status, 200)
        self.assertEqual(row["body"]["status"], "queued")
        self.assertEqual(row["body"]["sessionId"], "ses_1")

        status, missing = self.request("GET", "/api/v1/scans/missing")
        self.assertEqual(status, 404)
        self.assertEqual(missing["returnCode"], "BEE0003")

        status, acked = self.request(
            "POST",
            f"/api/v1/scans/{scan_id}/ack",
            {"sandboxId": "sb-1", "status": "done", "stats": {"messages": 2, "durationMs": 15}, "collectionId": "c1"},
        )
        self.assertEqual(status, 200)
        status, row = self.request("GET", f"/api/v1/scans/{scan_id}")
        self.assertEqual(row["body"]["status"], "done")
        self.assertEqual(row["body"]["collectionId"], "c1")
        self.assertEqual(row["body"]["stats"]["messages"], 2)
        self.assertTrue(row["body"]["ackedTime"])

        time.sleep(0.02)
        status, newer = self.request("POST", "/api/v1/scans", {"sandboxId": "sb-2", "sessionId": "ses_2"})
        self.assertEqual(status, 201)
        status, listing = self.request("GET", "/api/v1/scans?limit=10")
        self.assertEqual(status, 200)
        ids = [item["id"] for item in listing["body"]["scans"]]
        self.assertEqual(ids[0], newer["body"]["id"])
        self.assertIn(scan_id, ids)
        done = next(item for item in listing["body"]["scans"] if item["id"] == scan_id)
        self.assertEqual(done["status"], "done")

    def test_collection_insert_status_active(self) -> None:
        payload = {
            "sandboxId": "sb-1",
            "userId": "u-1",
            "collections": [
                {
                    "sessionId": "ses_active",
                    "sessionTitle": "回放",
                    "ruleIds": ["session-tools"],
                    "ruleNames": ["会话工具回放"],
                    "matchCoords": [],
                    "status": "active",
                }
            ],
        }
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["body"]["inserted"], 1)
        self.assertTrue(result["body"]["ids"])
        status, listing = self.request("GET", "/api/v1/collections?status=active&sessionId=ses_active")
        self.assertEqual(listing["body"]["total"], 1)
        self.assertEqual(listing["body"]["collections"][0]["status"], "active")

        payload["collections"][0]["sessionTitle"] = "覆盖"
        status, result = self.request("POST", "/api/v1/collections", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["body"]["updated"], 1)
        status, listing = self.request("GET", "/api/v1/collections?status=active&sessionId=ses_active")
        self.assertEqual(listing["body"]["collections"][0]["status"], "active")
        self.assertEqual(listing["body"]["collections"][0]["sessionTitle"], "覆盖")


class IdColumnWidthTestCase(unittest.TestCase):
    """单数 id 列统一 varchar(50)，复数列表字段保持原长度。"""

    def test_new_sqlite_schema_uses_varchar_50(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.db"
            db = Database(Settings(db_driver="sqlite", sqlite_path=path))
            conn = sqlite3.connect(path)
            expected = {
                "session_collection_rule": {
                    "id": "VARCHAR(50)",
                    "sandbox_ids": "VARCHAR(1024)",
                    "session_id": "VARCHAR(50)",
                },
                "session_collection": {
                    "id": "VARCHAR(50)",
                    "sandbox_id": "VARCHAR(50)",
                    "user_id": "VARCHAR(50)",
                    "session_id": "VARCHAR(50)",
                    "rule_ids": "VARCHAR(2000)",
                    "session_title": "VARCHAR(512)",
                },
                "like_message": {
                    "id": "VARCHAR(50)",
                    "sandbox_id": "VARCHAR(50)",
                    "user_id": "VARCHAR(50)",
                    "trace_id": "VARCHAR(50)",
                    "session_id": "VARCHAR(50)",
                    "description": "VARCHAR(1024)",
                },
                "session_scan": {
                    "id": "VARCHAR(50)",
                    "sandbox_id": "VARCHAR(50)",
                    "session_id": "VARCHAR(50)",
                    "rule_id": "VARCHAR(50)",
                    "collection_id": "VARCHAR(50)",
                },
            }
            for table, columns in expected.items():
                actual = {row[1]: row[2].upper() for row in conn.execute(f"PRAGMA table_info({table})")}
                for column, declared in columns.items():
                    self.assertEqual(actual.get(column), declared, f"{table}.{column}")
            conn.close()
            db.close()

    def test_singular_id_accepts_50_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.db"
            db = Database(Settings(db_driver="sqlite", sqlite_path=path))
            db.create_like(
                sandbox_id="s" * 50,
                user_id="u" * 50,
                trace_id="t" * 50,
                session_id="x" * 50,
                description="d",
                like_flag=1,
            )
            row = db.get_like("t" * 50)
            db.close()
            self.assertIsNotNone(row)
            self.assertEqual(row["sandbox_id"], "s" * 50)
            self.assertEqual(row["user_id"], "u" * 50)
            self.assertEqual(row["session_id"], "x" * 50)


class LikeSandboxColumnMigrationTestCase(unittest.TestCase):
    """旧 like_message 表缺 sandbox_id 时自动补列，且保留原数据。"""

    def test_old_table_gains_sandbox_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(path)
            conn.execute(
                """
                CREATE TABLE like_message (
                  id VARCHAR(50) NOT NULL PRIMARY KEY,
                  user_id VARCHAR(50) NOT NULL DEFAULT '',
                  trace_id VARCHAR(50) NOT NULL,
                  session_id VARCHAR(50) NOT NULL DEFAULT '',
                  description VARCHAR(1024) NOT NULL DEFAULT '',
                  like_flag INTEGER NOT NULL,
                  created_time TEXT NOT NULL,
                  UNIQUE(trace_id)
                )
                """
            )
            conn.execute(
                "INSERT INTO like_message (id, trace_id, like_flag, created_time) "
                "VALUES ('old1', 'trace_old', 1, '2026-12-03 10:00:00')"
            )
            conn.commit()
            conn.close()

            db = Database(Settings(db_driver="sqlite", sqlite_path=path))
            row = db.get_like("trace_old")
            db.close()

            self.assertIsNotNone(row)
            self.assertEqual(row["sandbox_id"], "")
            self.assertEqual(row["trace_id"], "trace_old")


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


class SchemaInitTestCase(unittest.TestCase):
    """建表策略：仅 SQLite 自动建表，TDSQL 完全交给人工。"""

    def test_tdsql_skips_all_ddl(self) -> None:
        from unittest.mock import MagicMock

        settings = Settings(
            db_driver="tdsql",
            tdsql_host="h",
            tdsql_user="u",
            tdsql_database="d",
        )
        fake_cursor = MagicMock()
        fake_conn = MagicMock()
        fake_conn.cursor.return_value = fake_cursor
        cm = MagicMock()
        cm.__enter__.return_value = fake_conn
        with patch.object(Database, "_connect", return_value=MagicMock()), patch.object(
            Database, "connection", return_value=cm
        ):
            Database(settings)
        fake_cursor.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()

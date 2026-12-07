"""session-manage 数据访问层：SQLite（本地）与 TDSQL（pymysql）双后端。"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Mapping

from config import Settings

logger = logging.getLogger(__name__)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_run_token() -> str:
    """规则立即执行令牌：微秒级时间戳，采集端按令牌去重，避免重复执行。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


def new_id() -> str:
    """生成 32 位十六进制 id（如 00025269a153e0eabe6258996892082d）。"""
    return uuid.uuid4().hex


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_safe(value: Any) -> Any:
    """把数据库驱动返回的非 JSON 原生类型转成可序列化值。

    TDSQL(pymysql) 会把 DATETIME/DATE 读成 datetime/date，把 DECIMAL 读成 Decimal；
    SQLite 则全是字符串/整数。统一在这里规范化，避免 HTTP 层 json.dumps 报错。
    """
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return value


def normalize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: json_safe(value) for key, value in dict(row).items()}


class Database:
    """薄封装的连接池 + SQL 适配。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.driver = settings.db_driver
        if self.driver == "tdsql":
            missing = [
                name
                for name, value in (
                    ("host", settings.tdsql_host),
                    ("user", settings.tdsql_user),
                    ("database", settings.tdsql_database),
                )
                if not value
            ]
            if missing:
                raise RuntimeError(
                    "TDSQL 配置缺失: "
                    + ", ".join(missing)
                    + f"（请配置 {settings.config_path} 的 [database]，或对应环境变量）"
                )
        self._pool: queue.Queue[Any] = queue.Queue(maxsize=settings.db_pool_size)
        for _ in range(settings.db_pool_size):
            self._pool.put(self._connect())
        self.init_schema()

    # ------------------------------------------------------------------ #
    def _connect(self) -> Any:
        if self.driver == "sqlite":
            path = Path(self.settings.sqlite_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            return conn

        try:
            import pymysql  # type: ignore
            import pymysql.cursors  # type: ignore
        except ImportError as exc:  # pragma: no cover - 环境缺失时启动即失败
            raise RuntimeError("DB_DRIVER=tdsql 需要安装 pymysql>=1.1") from exc

        kwargs: dict[str, Any] = {
            "host": self.settings.tdsql_host,
            "port": self.settings.tdsql_port,
            "user": self.settings.tdsql_user,
            "password": self.settings.tdsql_password,
            "database": self.settings.tdsql_database,
            "charset": self.settings.tdsql_charset,
            "autocommit": True,
            "cursorclass": pymysql.cursors.DictCursor,
        }
        if self.settings.tdsql_ssl:
            kwargs["ssl"] = {"ssl": {}}
        return pymysql.connect(**kwargs)

    @contextmanager
    def connection(self) -> Iterator[Any]:
        conn = self._pool.get()
        try:
            if self.driver == "tdsql":
                conn.ping(reconnect=True)
            yield conn
        except Exception:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = self._connect()
            raise
        finally:
            self._pool.put(conn)

    def adapt(self, sql: str) -> str:
        return sql.replace("%s", "?") if self.driver == "sqlite" else sql

    # ------------------------------------------------------------------ #
    def init_schema(self) -> None:
        # 仅 SQLite 由程序自动建表；TDSQL 表结构一律由人工提前创建，
        # 程序不做任何 CREATE TABLE / ALTER TABLE，避免误改线上表结构。
        if self.driver != "sqlite":
            logger.info("TDSQL 模式跳过自动建表，表结构请人工创建")
            return
        ddl = [
            """
            CREATE TABLE IF NOT EXISTS session_collection_rule (
              id          VARCHAR(50) NOT NULL PRIMARY KEY,
              name        VARCHAR(128) NOT NULL,
              pattern     TEXT NOT NULL,
              description VARCHAR(512) NOT NULL DEFAULT '',
              enabled     INTEGER NOT NULL DEFAULT 1,
              sandbox_ids VARCHAR(1024) NOT NULL DEFAULT '',
              schedule_iterval INTEGER NOT NULL DEFAULT 0,
              session_id  VARCHAR(50) NOT NULL DEFAULT '',
              run_requested_time VARCHAR(32) NOT NULL DEFAULT '',
              last_run_time VARCHAR(32) NOT NULL DEFAULT '',
              last_run_sandbox_id VARCHAR(50) NOT NULL DEFAULT '',
              last_run_status VARCHAR(16) NOT NULL DEFAULT '',
              last_run_stats TEXT NOT NULL DEFAULT '',
              created_time  TEXT NOT NULL,
              updated_time  TEXT NOT NULL,
              deleted     INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_rule_active ON session_collection_rule(deleted, enabled)",
            """
            CREATE TABLE IF NOT EXISTS session_collection (
              id            VARCHAR(50) NOT NULL PRIMARY KEY,
              sandbox_id    VARCHAR(50) NOT NULL,
              user_id       VARCHAR(50) NOT NULL DEFAULT '',
              session_id    VARCHAR(50) NOT NULL,
              session_title VARCHAR(512) NOT NULL DEFAULT '',
              rule_ids      VARCHAR(2000) NOT NULL DEFAULT '[]',
              rule_names    TEXT NOT NULL DEFAULT '[]',
              match_coords  TEXT NOT NULL DEFAULT '[]',
              status        VARCHAR(16) NOT NULL DEFAULT 'pending',
              created_time    TEXT NOT NULL,
              updated_time    TEXT NOT NULL,
              UNIQUE(sandbox_id, session_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_collection_updated ON session_collection(updated_time)",
            """
            CREATE TABLE IF NOT EXISTS like_message (
              id          VARCHAR(50) NOT NULL PRIMARY KEY,
              sandbox_id  VARCHAR(50) NOT NULL DEFAULT '',
              user_id     VARCHAR(50) NOT NULL DEFAULT '',
              trace_id    VARCHAR(50) NOT NULL,
              session_id  VARCHAR(50) NOT NULL DEFAULT '',
              description VARCHAR(1024) NOT NULL DEFAULT '',
              like_flag   INTEGER NOT NULL,
              created_time  TEXT NOT NULL,
              UNIQUE(trace_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_like_user ON like_message(user_id, created_time)",
            """
            CREATE TABLE IF NOT EXISTS session_scan (
              id            VARCHAR(50) NOT NULL PRIMARY KEY,
              sandbox_id    VARCHAR(50) NOT NULL,
              session_id    VARCHAR(50) NOT NULL,
              status        VARCHAR(16) NOT NULL DEFAULT 'queued',
              rule_id       VARCHAR(50) NOT NULL DEFAULT '',
              requested_time VARCHAR(32) NOT NULL,
              acked_time    VARCHAR(32) NOT NULL DEFAULT '',
              collection_id VARCHAR(50) NOT NULL DEFAULT '',
              stats         TEXT NOT NULL DEFAULT '',
              error         VARCHAR(1024) NOT NULL DEFAULT ''
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_scan_status ON session_scan(status, requested_time)",
        ]
        with self.connection() as conn:
            cur = conn.cursor()
            for statement in ddl:
                cur.execute(statement)
            self._ensure_like_sandbox_column(cur)
            self._ensure_rule_run_columns(cur)
            self._ensure_collection_status(cur)
            self._ensure_rule_session_column(cur)
            self._ensure_scan_rule_column(cur)
            cur.close()
            conn.commit()

    def _table_columns(self, cur: Any, table: str) -> set[str]:
        """读取表的现有列名，仅用于新增列的兼容补齐。"""
        if self.driver == "sqlite":
            cur.execute(f"PRAGMA table_info({table})")
            return {str(row[1]) for row in cur.fetchall()}
        cur.execute(f"SHOW COLUMNS FROM `{table}`")
        return {str(row["Field"]) for row in cur.fetchall()}

    def _ensure_like_sandbox_column(self, cur: Any) -> None:
        """like_message 新增 sandbox_id：旧表缺列时原位补列，保留原数据。"""
        if "sandbox_id" in self._table_columns(cur, "like_message"):
            return
        cur.execute(
            "ALTER TABLE like_message ADD COLUMN sandbox_id VARCHAR(50) NOT NULL DEFAULT ''"
        )
        logger.info("旧库补列: like_message.sandbox_id")

    def _ensure_rule_run_columns(self, cur: Any) -> None:
        """规则表新增立即执行相关列：旧库缺列时原位补列，保留原数据。"""
        columns = {
            "run_requested_time": "VARCHAR(32) NOT NULL DEFAULT ''",
            "last_run_time": "VARCHAR(32) NOT NULL DEFAULT ''",
            "last_run_sandbox_id": "VARCHAR(50) NOT NULL DEFAULT ''",
            "last_run_status": "VARCHAR(16) NOT NULL DEFAULT ''",
            "last_run_stats": "TEXT NOT NULL DEFAULT ''",
        }
        names = self._table_columns(cur, "session_collection_rule")
        for name, ddl in columns.items():
            if name in names:
                continue
            cur.execute(f"ALTER TABLE session_collection_rule ADD COLUMN {name} {ddl}")
            logger.info("旧库补列: session_collection_rule.%s", name)

    def _ensure_collection_status(self, cur: Any) -> None:
        """session_collection 新增 status：旧表缺列时原位补列，保留原数据。"""
        if "status" not in self._table_columns(cur, "session_collection"):
            cur.execute(
                "ALTER TABLE session_collection ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'pending'"
            )
            logger.info("旧库补列: session_collection.status")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_collection_status ON session_collection(status)")

    def _ensure_rule_session_column(self, cur: Any) -> None:
        """规则表新增 session_id：按会话导入与正则规则共用同一张表。"""
        if "session_id" in self._table_columns(cur, "session_collection_rule"):
            return
        cur.execute(
            "ALTER TABLE session_collection_rule ADD COLUMN session_id VARCHAR(50) NOT NULL DEFAULT ''"
        )
        logger.info("旧库补列: session_collection_rule.session_id")

    def _ensure_scan_rule_column(self, cur: Any) -> None:
        """扫描任务关联规则 id：回执时回写该规则 last_run_*。"""
        if "rule_id" in self._table_columns(cur, "session_scan"):
            return
        cur.execute(
            "ALTER TABLE session_scan ADD COLUMN rule_id VARCHAR(50) NOT NULL DEFAULT ''"
        )
        logger.info("旧库补列: session_scan.rule_id")

    # ------------------------------------------------------------------ #
    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connection() as conn:
            cur = conn.cursor()
            cur.execute(self.adapt(sql), params)
            row = cur.fetchone()
            cur.close()
            if row is None:
                return None
            return normalize_row(row)

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connection() as conn:
            cur = conn.cursor()
            cur.execute(self.adapt(sql), params)
            rows = cur.fetchall()
            cur.close()
            return [normalize_row(row) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """执行写入，返回受影响行数。"""
        with self.connection() as conn:
            cur = conn.cursor()
            cur.execute(self.adapt(sql), params)
            affected = int(cur.rowcount or 0)
            cur.close()
            if self.driver == "sqlite":
                conn.commit()
            return affected

    def db_ok(self) -> bool:
        try:
            return self.query_one("SELECT 1 AS ok") is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("数据库健康检查失败: %s", exc)
            return False

    def close(self) -> None:
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ #
    # session_collection_rule CRUD
    # ------------------------------------------------------------------ #
    def list_rules(self, *, enabled_only: bool = False, include_deleted: bool = False) -> list[dict[str, Any]]:
        where: list[str] = []
        if not include_deleted:
            where.append("deleted = %s")
        if enabled_only:
            where.append("enabled = %s")
        sql = "SELECT * FROM session_collection_rule"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC"
        params: list[Any] = []
        if not include_deleted:
            params.append(0)
        if enabled_only:
            params.append(1)
        return self.query_all(sql, tuple(params))

    def get_rule(self, rule_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM session_collection_rule WHERE id = %s", (rule_id,))

    def create_rule(self, data: Mapping[str, Any]) -> dict[str, Any]:
        now = now_str()
        rule_id = new_id()
        self.execute(
            """
            INSERT INTO session_collection_rule (id, name, pattern, description, enabled, sandbox_ids,
                               session_id, schedule_iterval, created_time, updated_time, deleted)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0)
            """,
            (
                rule_id,
                data["name"],
                data["pattern"],
                data.get("description", ""),
                1 if data.get("enabled", True) else 0,
                data.get("sandbox_ids", ""),
                data.get("session_id", ""),
                int(data.get("schedule_iterval") or 0),
                now,
                now,
            ),
        )
        return self.get_rule(rule_id)  # type: ignore[return-value]

    def update_rule(self, rule_id: str, data: Mapping[str, Any]) -> dict[str, Any] | None:
        current = self.get_rule(rule_id)
        if current is None or int(current.get("deleted") or 0):
            return None
        mapping = {
            "name": "name",
            "pattern": "pattern",
            "description": "description",
            "enabled": "enabled",
            "sandbox_ids": "sandbox_ids",
            "session_id": "session_id",
            "schedule_iterval": "schedule_iterval",
        }
        sets: list[str] = []
        params: list[Any] = []
        for key, column in mapping.items():
            if key not in data:
                continue
            value = data[key]
            if key == "enabled":
                value = 1 if value else 0
            elif key == "schedule_iterval":
                value = int(value or 0)
            sets.append(f"{column} = %s")
            params.append(value)
        sets.append("updated_time = %s")
        params.append(now_str())
        params.append(rule_id)
        self.execute(f"UPDATE session_collection_rule SET {', '.join(sets)} WHERE id = %s AND deleted = 0", tuple(params))
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: str) -> dict[str, Any] | None:
        current = self.get_rule(rule_id)
        if current is None:
            return None
        if not int(current.get("deleted") or 0):
            self.execute("UPDATE session_collection_rule SET deleted = 1, updated_time = %s WHERE id = %s", (now_str(), rule_id))
        return self.get_rule(rule_id)

    def request_rule_run(self, rule_id: str) -> dict[str, Any] | None:
        """写入立即执行令牌；采集服务在下一次规则轮询时看到新令牌即触发强制扫描。"""
        current = self.get_rule(rule_id)
        if current is None or int(current.get("deleted") or 0):
            return None
        self.execute(
            "UPDATE session_collection_rule SET run_requested_time = %s WHERE id = %s",
            (new_run_token(), rule_id),
        )
        return self.get_rule(rule_id)

    def queue_session_scan(self, rule: Mapping[str, Any]) -> dict[str, Any] | None:
        """按会话规则入队扫描，并在规则列表里标成排队中。"""
        rule_id = str(rule.get("id") or "")
        current = self.get_rule(rule_id)
        if current is None or int(current.get("deleted") or 0):
            return None
        boxes = [item.strip() for item in str(current.get("sandbox_ids") or "").split(",") if item.strip()]
        session_id = str(current.get("session_id") or "").strip()
        if len(boxes) != 1 or not session_id:
            return current
        self.create_scan(sandbox_id=boxes[0], session_id=session_id, rule_id=rule_id)
        self.execute(
            """
            UPDATE session_collection_rule
            SET last_run_time = %s, last_run_sandbox_id = %s, last_run_status = %s, last_run_stats = %s
            WHERE id = %s
            """,
            (now_str(), boxes[0], "queued", dumps_json({"stats": {}, "error": ""}), rule_id),
        )
        return self.get_rule(rule_id)

    def ack_rule_run(
        self,
        rule_id: str,
        *,
        sandbox_id: str,
        status: str,
        stats: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """采集服务回执执行结果：记录最近一次执行的时间、沙箱、状态与统计。"""
        current = self.get_rule(rule_id)
        if current is None:
            return None
        self.execute(
            """
            UPDATE session_collection_rule
            SET last_run_time = %s, last_run_sandbox_id = %s, last_run_status = %s, last_run_stats = %s
            WHERE id = %s
            """,
            (now_str(), sandbox_id, status, dumps_json(dict(stats)), rule_id),
        )
        return self.get_rule(rule_id)

    def rule_version(self) -> str:
        """规则集版本：规则增删改、执行令牌或待扫描会话变化时都会改变，供长轮询判断。"""
        row = self.query_one(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(MAX(updated_time), '') AS u,
                   COALESCE(MAX(run_requested_time), '') AS r
            FROM session_collection_rule
            """
        ) or {}
        scan = {"n": 0, "r": ""}
        try:
            scan = self.query_one(
                """
                SELECT COUNT(*) AS n,
                       COALESCE(MAX(requested_time), '') AS r
                FROM session_scan
                WHERE status = %s
                """,
                ("queued",),
            ) or scan
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 session_scan 版本失败: %s", exc)
        return f"{row.get('n') or 0}|{row.get('u') or ''}|{row.get('r') or ''}|{scan.get('n') or 0}|{scan.get('r') or ''}"

    # ------------------------------------------------------------------ #
    # session_collection
    # ------------------------------------------------------------------ #
    def upsert_collections(
        self,
        *,
        sandbox_id: str,
        user_id: str,
        rows: list[Mapping[str, Any]],
    ) -> tuple[int, int, int, list[dict[str, Any]], list[str]]:
        inserted = updated = 0
        failures: list[dict[str, Any]] = []
        ids: list[str] = []

        with self.connection() as conn:
            cur = conn.cursor()
            for index, row in enumerate(rows):
                try:
                    session_id = str(row["sessionId"])
                    collected_at = str(row.get("collectedAt") or now_str())
                    existing = None
                    cur.execute(
                        self.adapt("SELECT id FROM session_collection WHERE sandbox_id = %s AND session_id = %s"),
                        (sandbox_id, session_id),
                    )
                    existing = cur.fetchone()
                    status = str(row.get("status") or "pending").strip() or "pending"
                    if status not in {"pending", "active", "rejected"}:
                        status = "pending"
                    values = (
                        new_id(),
                        sandbox_id,
                        user_id,
                        session_id,
                        str(row.get("sessionTitle") or ""),
                        dumps_json(row.get("ruleIds") or []),
                        dumps_json(row.get("ruleNames") or []),
                        dumps_json(row.get("matchCoords") or []),
                        status,
                        collected_at,
                    )
                    if existing:
                        cur.execute(
                            self.adapt(
                                """
                                UPDATE session_collection
                                SET user_id = %s, session_title = %s, rule_ids = %s,
                                    rule_names = %s, match_coords = %s, updated_time = %s
                                WHERE sandbox_id = %s AND session_id = %s
                                """
                            ),
                            (
                                user_id,
                                str(row.get("sessionTitle") or ""),
                                dumps_json(row.get("ruleIds") or []),
                                dumps_json(row.get("ruleNames") or []),
                                dumps_json(row.get("matchCoords") or []),
                                collected_at,
                                sandbox_id,
                                session_id,
                            ),
                        )
                        updated += 1
                        ids.append(str(existing["id"]))
                    else:
                        cur.execute(
                            self.adapt(
                                """
                                INSERT INTO session_collection
                                  (id, sandbox_id, user_id, session_id, session_title,
                                   rule_ids, rule_names, match_coords, status, created_time, updated_time)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """
                            ),
                            (*values, collected_at),
                        )
                        inserted += 1
                        ids.append(str(values[0]))
                except Exception as exc:  # noqa: BLE001
                    failures.append(
                        {"index": index, "sessionId": str(row.get("sessionId") or ""), "reason": str(exc)}
                    )
            cur.close()
            if self.driver == "sqlite":
                conn.commit()
        return inserted, updated, len(failures), failures, ids

    def list_collections(
        self,
        *,
        sandbox_id: str | None = None,
        session_id: str | None = None,
        rule_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        where: list[str] = []
        params: list[Any] = []
        if sandbox_id is not None:
            where.append("sandbox_id = %s")
            params.append(sandbox_id)
        if session_id is not None:
            where.append("session_id = %s")
            params.append(session_id)
        if rule_id is not None:
            if self.driver == "sqlite":
                where.append("EXISTS (SELECT 1 FROM json_each(session_collection.rule_ids) WHERE json_each.value = %s)")
                params.append(rule_id)
            else:
                where.append("JSON_CONTAINS(rule_ids, %s)")
                params.append(json.dumps(rule_id))
        if start_time:
            where.append("updated_time >= %s")
            params.append(start_time)
        if end_time:
            where.append("updated_time <= %s")
            params.append(end_time)
        if status:
            where.append("status = %s")
            params.append(status)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.query_one(f"SELECT COUNT(*) AS n FROM session_collection{clause}", tuple(params))["n"]
        rows = self.query_all(
            f"SELECT * FROM session_collection{clause} ORDER BY updated_time DESC, id DESC LIMIT %s OFFSET %s",
            (*params, limit, offset),
        )
        return int(total), rows

    def collection_counts(self) -> tuple[int, int]:
        rule_count = int(self.query_one("SELECT COUNT(*) AS n FROM session_collection_rule WHERE deleted = 0")["n"])
        collection_count = int(self.query_one("SELECT COUNT(*) AS n FROM session_collection")["n"])
        return rule_count, collection_count

    def get_collection(self, collection_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM session_collection WHERE id = %s", (collection_id,))

    def set_collection_status(self, collection_id: str, status: str) -> dict[str, Any] | None:
        current = self.get_collection(collection_id)
        if current is None:
            return None
        self.execute(
            "UPDATE session_collection SET status = %s, updated_time = %s WHERE id = %s",
            (status, now_str(), collection_id),
        )
        return self.get_collection(collection_id)

    # ------------------------------------------------------------------ #
    # session_scan：按会话导入回放集
    # ------------------------------------------------------------------ #
    def create_scan(self, *, sandbox_id: str, session_id: str, rule_id: str = "") -> dict[str, Any]:
        scan_id = new_id()
        now = new_run_token()
        self.execute(
            """
            INSERT INTO session_scan
              (id, sandbox_id, session_id, rule_id, status, requested_time, acked_time, collection_id, stats, error)
            VALUES (%s, %s, %s, %s, 'queued', %s, '', '', '', '')
            """,
            (scan_id, sandbox_id, session_id, rule_id, now),
        )
        return self.get_scan(scan_id)  # type: ignore[return-value]

    def get_scan(self, scan_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM session_scan WHERE id = %s", (scan_id,))

    def list_queued_scans(self) -> list[dict[str, Any]]:
        try:
            return self.query_all(
                "SELECT * FROM session_scan WHERE status = %s ORDER BY requested_time ASC, id ASC",
                ("queued",),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 session_scan 队列失败: %s", exc)
            return []

    def list_scans(self, *, limit: int = 20) -> list[dict[str, Any]]:
        cap = min(max(1, int(limit)), 100)
        try:
            return self.query_all(
                "SELECT * FROM session_scan ORDER BY requested_time DESC, id DESC LIMIT %s",
                (cap,),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 session_scan 列表失败: %s", exc)
            return []

    def ack_scan(
        self,
        scan_id: str,
        *,
        status: str,
        sandbox_id: str,
        stats: Mapping[str, Any],
        collection_id: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        current = self.get_scan(scan_id)
        if current is None:
            return None
        self.execute(
            """
            UPDATE session_scan
            SET status = %s, acked_time = %s, collection_id = %s, stats = %s, error = %s
            WHERE id = %s
            """,
            (
                status,
                now_str(),
                collection_id,
                dumps_json(dict(stats)),
                error,
                scan_id,
            ),
        )
        row = self.get_scan(scan_id)
        linked = str(current.get("rule_id") or "").strip()
        if linked:
            payload: dict[str, Any] = {
                "runRequestedTime": str(current.get("requested_time") or ""),
                "stats": dict(stats),
            }
            if error:
                payload["error"] = error
            self.ack_rule_run(
                linked,
                sandbox_id=sandbox_id or str(current.get("sandbox_id") or ""),
                status=status,
                stats=payload,
            )
        return row

    # ------------------------------------------------------------------ #
    # like_message：会话点赞 / 点踩（trace_id 唯一）
    # ------------------------------------------------------------------ #
    def get_like(self, trace_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM like_message WHERE trace_id = %s", (trace_id,))

    def create_like(
        self,
        *,
        user_id: str,
        trace_id: str,
        session_id: str,
        description: str,
        like_flag: int,
        sandbox_id: str = "",
    ) -> dict[str, Any]:
        """按 trace_id 幂等点赞/点踩。

        sandbox_id 仅在插入时写入；已存在的记录不因重复点赞而改沙箱。
        已存在且 like_flag 相同 -> 不改数据，直接返回原记录；
        已存在但 like_flag 不同 -> 更新 like_flag（同一条 trace 改判）；
        不存在 -> 插入新记录。
        """
        existing = self.get_like(trace_id)
        if existing is not None:
            if int(existing.get("like_flag") or 0) != like_flag:
                self.execute(
                    "UPDATE like_message SET like_flag = %s WHERE trace_id = %s",
                    (like_flag, trace_id),
                )
            return self.get_like(trace_id)  # type: ignore[return-value]
        self.execute(
            """
            INSERT INTO like_message
              (id, sandbox_id, user_id, trace_id, session_id, description, like_flag, created_time)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (new_id(), sandbox_id, user_id, trace_id, session_id, description, like_flag, now_str()),
        )
        return self.get_like(trace_id)  # type: ignore[return-value]

    def delete_like(self, trace_id: str) -> bool:
        return self.execute("DELETE FROM like_message WHERE trace_id = %s", (trace_id,)) > 0

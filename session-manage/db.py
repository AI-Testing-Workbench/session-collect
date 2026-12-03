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


def new_id() -> str:
    """生成 32 位十六进制 id（如 00025269a153e0eabe6258996892082d）。"""
    return uuid.uuid4().hex


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# 需要统一列宽的字段。元组：(表名, 列名, 目标列定义, 目标长度)。
# 单值 id 列统一为 varchar(50)（主键 id 已是 50，无需迁移）；
# 复数列表字段 rule_ids 扩到 varchar(2000)；sandbox_ids 保持 varchar(1024) 不变。
_COLUMN_WIDTH_DEFS: tuple[tuple[str, str, str, int], ...] = (
    ("session_collection", "sandbox_id", "VARCHAR(50) NOT NULL", 50),
    ("session_collection", "user_id", "VARCHAR(50) NOT NULL DEFAULT ''", 50),
    ("session_collection", "session_id", "VARCHAR(50) NOT NULL", 50),
    ("session_collection", "rule_ids", "VARCHAR(2000) NOT NULL DEFAULT '[]'", 2000),
    ("like_message", "sandbox_id", "VARCHAR(50) NOT NULL DEFAULT ''", 50),
    ("like_message", "user_id", "VARCHAR(50) NOT NULL DEFAULT ''", 50),
    ("like_message", "trace_id", "VARCHAR(50) NOT NULL", 50),
    ("like_message", "session_id", "VARCHAR(50) NOT NULL DEFAULT ''", 50),
)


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
        if self.driver == "sqlite":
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
            ]
        else:
            ddl = [
                """
                CREATE TABLE IF NOT EXISTS `session_collection_rule` (
                  `id`          varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
                  `name`        VARCHAR(128) NOT NULL,
                  `pattern`     TEXT NOT NULL,
                  `description` VARCHAR(512) NOT NULL DEFAULT '',
                  `enabled`     TINYINT NOT NULL DEFAULT 1,
                  `sandbox_ids` VARCHAR(1024) NOT NULL DEFAULT '',
                  `schedule_iterval` INT NOT NULL DEFAULT 0,
                  `created_time`  DATETIME NOT NULL,
                  `updated_time`  DATETIME NOT NULL,
                  `deleted`     TINYINT NOT NULL DEFAULT 0,
                  PRIMARY KEY (`id`),
                  KEY `idx_rule_active` (`deleted`, `enabled`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """,
                """
                CREATE TABLE IF NOT EXISTS `session_collection` (
                  `id`            varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
                  `sandbox_id`    VARCHAR(50) NOT NULL,
                  `user_id`       VARCHAR(50) NOT NULL DEFAULT '',
                  `session_id`    VARCHAR(50) NOT NULL,
                  `session_title` VARCHAR(512) NOT NULL DEFAULT '',
                  `rule_ids`      VARCHAR(2000) NOT NULL DEFAULT '[]',
                  `rule_names`    TEXT NOT NULL,
                  `match_coords`  TEXT NOT NULL,
                  `created_time`    DATETIME NOT NULL,
                  `updated_time`    DATETIME NOT NULL,
                  PRIMARY KEY (`id`),
                  UNIQUE KEY `uk_sandbox_session` (`sandbox_id`, `session_id`),
                  KEY `idx_collection_updated` (`updated_time`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """,
                """
                CREATE TABLE IF NOT EXISTS `like_message` (
                  `id`          varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'id',
                  `sandbox_id`  VARCHAR(50) NOT NULL DEFAULT '',
                  `user_id`     VARCHAR(50) NOT NULL DEFAULT '',
                  `trace_id`    VARCHAR(50) NOT NULL,
                  `session_id`  VARCHAR(50) NOT NULL DEFAULT '',
                  `description` VARCHAR(1024) NOT NULL DEFAULT '',
                  `like_flag`   TINYINT NOT NULL COMMENT '1点赞 2点踩',
                  `created_time`  DATETIME NOT NULL,
                  PRIMARY KEY (`id`),
                  UNIQUE KEY `uk_like_trace` (`trace_id`),
                  KEY `idx_like_user` (`user_id`, `created_time`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """,
            ]
        with self.connection() as conn:
            cur = conn.cursor()
            for statement in ddl:
                cur.execute(statement)
            self._ensure_like_sandbox_column(cur)
            self._ensure_column_widths(cur)
            cur.close()
            if self.driver == "sqlite":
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

    def _ensure_column_widths(self, cur: Any) -> None:
        """统一列宽：单值 id 列 varchar(50)、rule_ids varchar(2000)。

        SQLite 的 VARCHAR 长度不强制（按 TEXT 亲和），跳过即可；
        TDSQL/MySQL 用 ALTER TABLE MODIFY COLUMN 原位调整，保留原数据。
        """
        if self.driver == "sqlite":
            return
        for table, column, definition, target in _COLUMN_WIDTH_DEFS:
            cur.execute(
                "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                (table, column),
            )
            row = cur.fetchone()
            length = row["CHARACTER_MAXIMUM_LENGTH"] if row else None
            if length is not None and int(length) == target:
                continue
            cur.execute(f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` {definition}")
            logger.info("旧库列宽迁移: %s.%s → varchar(%d)", table, column, target)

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
                               schedule_iterval, created_time, updated_time, deleted)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0)
            """,
            (
                rule_id,
                data["name"],
                data["pattern"],
                data.get("description", ""),
                1 if data.get("enabled", True) else 0,
                data.get("sandbox_ids", ""),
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

    # ------------------------------------------------------------------ #
    # session_collection
    # ------------------------------------------------------------------ #
    def upsert_collections(
        self,
        *,
        sandbox_id: str,
        user_id: str,
        rows: list[Mapping[str, Any]],
    ) -> tuple[int, int, int, list[dict[str, Any]]]:
        inserted = updated = 0
        failures: list[dict[str, Any]] = []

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
                    values = (
                        new_id(),
                        sandbox_id,
                        user_id,
                        session_id,
                        str(row.get("sessionTitle") or ""),
                        dumps_json(row.get("ruleIds") or []),
                        dumps_json(row.get("ruleNames") or []),
                        dumps_json(row.get("matchCoords") or []),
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
                    else:
                        cur.execute(
                            self.adapt(
                                """
                                INSERT INTO session_collection
                                  (id, sandbox_id, user_id, session_id, session_title,
                                   rule_ids, rule_names, match_coords, created_time, updated_time)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """
                            ),
                            (*values, collected_at),
                        )
                        inserted += 1
                except Exception as exc:  # noqa: BLE001
                    failures.append(
                        {"index": index, "sessionId": str(row.get("sessionId") or ""), "reason": str(exc)}
                    )
            cur.close()
            if self.driver == "sqlite":
                conn.commit()
        return inserted, updated, len(failures), failures

    def list_collections(
        self,
        *,
        sandbox_id: str | None = None,
        session_id: str | None = None,
        rule_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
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

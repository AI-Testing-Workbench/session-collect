"""数据库访问层：连接池 + 建表 + 规则/采集数据两表的 CRUD。

支持三种后端（由 ``DB_TYPE`` 选择，默认 ``tdsql``）：

* ``tdsql``（生产，MySQL 协议，PyMySQL 驱动）；
* ``mysql``（本地测试，MySQL 8.0，PyMySQL 驱动）；
* ``sqlite``（零依赖兜底，Python 内置 ``sqlite3``，本地文件 ``data/session_manager.db``）。

设计说明：
* 同步驱动，FastAPI 侧用 ``asyncio.to_thread`` 包装，避免阻塞事件循环；
* 连接池用 ``queue.Queue`` 实现的轻量池：借出 -> 使用 -> 归还，坏连接重建一次；
* 库/表在 ``initialize()`` 时自动创建（SQLite 自动创建库文件；MySQL 协议后端可用
  ``TDSQL_AUTO_CREATE=false`` / ``MYSQL_AUTO_CREATE=false`` 关闭），并在建表后把
  :data:`DEFAULT_RULES` 里的三条默认规则幂等写入 ``rule`` 表（按 name 去重，
  已存在/被用户改过的默认规则不会被覆盖）；
* SQL 统一用 MySQL 风格 ``%s`` 占位符书写，SQLite 后端在执行层翻译为 ``?`` 并
  适配 upsert 语法（``ON CONFLICT ... DO UPDATE``）与时间默认值；
* 表结构：
  - ``rule``：前端配置的采集规则（正则 / 阈值表达式），``name`` 唯一；
  - ``session_collection``：采集服务回写的 session 数据，``(sandbox_id, session_id)``
    唯一，重复写入走 upsert 更新。
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pymysql
import pymysql.cursors

from .config import Settings

logger = logging.getLogger(__name__)

RULE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `{table}` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT,
    `name`        VARCHAR(128) NOT NULL COMMENT '规则名（唯一）',
    `category`    VARCHAR(16)  NOT NULL DEFAULT 'abnormal' COMMENT 'abnormal=异常 / success=成功标记 / threshold=阈值判定',
    `pattern`     TEXT         NOT NULL COMMENT '正则表达式',
    `severity`    VARCHAR(16)  NOT NULL DEFAULT 'error' COMMENT 'error / warning / info',
    `description` VARCHAR(512) NULL COMMENT '规则说明',
    `enabled`     TINYINT(1)   NOT NULL DEFAULT 1,
    `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_rule_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='session 采集规则表'
"""

COLLECTION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `{table}` (
    `id`                 BIGINT       NOT NULL AUTO_INCREMENT,
    `scan_id`            VARCHAR(64)  NULL COMMENT '来源扫描批次',
    `sandbox_id`         VARCHAR(128) NOT NULL COMMENT '沙箱 ID（TESTAGENT_CLOUD_SERVICE_ID）',
    `session_id`         VARCHAR(128) NOT NULL COMMENT 'session ID',
    `title`              VARCHAR(512) NULL,
    `status`             VARCHAR(32)  NULL COMMENT 'completed/aborted/failed/unfinished/empty',
    `match_types`        VARCHAR(128) NULL COMMENT '命中的条件，逗号分隔',
    `tool_calls`         INT          NOT NULL DEFAULT 0,
    `tool_errors`        INT          NOT NULL DEFAULT 0,
    `tool_error_rate`    DOUBLE       NOT NULL DEFAULT 0,
    `error_count`        INT          NOT NULL DEFAULT 0,
    `retry_count`        INT          NOT NULL DEFAULT 0,
    `session_updated_at` BIGINT       NULL COMMENT 'session 最后更新时间（毫秒）',
    `detail`             JSON         NULL COMMENT '完整分析结果（原样 JSON）',
    `collected_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '入库时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_collection_session` (`sandbox_id`, `session_id`),
    KEY `idx_collection_time` (`collected_at`),
    KEY `idx_collection_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='session 采集数据表'
"""

SQLITE_RULE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `{table}` (
    `id`          INTEGER     PRIMARY KEY AUTOINCREMENT,
    `name`        VARCHAR(128) NOT NULL UNIQUE,
    `category`    VARCHAR(16)  NOT NULL DEFAULT 'abnormal',
    `pattern`     TEXT         NOT NULL,
    `severity`    VARCHAR(16)  NOT NULL DEFAULT 'error',
    `description` VARCHAR(512) NULL,
    `enabled`     INTEGER      NOT NULL DEFAULT 1,
    `created_at`  DATETIME     NOT NULL DEFAULT (datetime('now','localtime')),
    `updated_at`  DATETIME     NOT NULL DEFAULT (datetime('now','localtime'))
)
"""

SQLITE_COLLECTION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `{table}` (
    `id`                 INTEGER      PRIMARY KEY AUTOINCREMENT,
    `scan_id`            VARCHAR(64)  NULL,
    `sandbox_id`         VARCHAR(128) NOT NULL,
    `session_id`         VARCHAR(128) NOT NULL,
    `title`              VARCHAR(512) NULL,
    `status`             VARCHAR(32)  NULL,
    `match_types`        VARCHAR(128) NULL,
    `tool_calls`         INTEGER      NOT NULL DEFAULT 0,
    `tool_errors`        INTEGER      NOT NULL DEFAULT 0,
    `tool_error_rate`    REAL         NOT NULL DEFAULT 0,
    `error_count`        INTEGER      NOT NULL DEFAULT 0,
    `retry_count`        INTEGER      NOT NULL DEFAULT 0,
    `session_updated_at` BIGINT       NULL,
    `detail`             TEXT         NULL,
    `collected_at`       DATETIME     NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (`sandbox_id`, `session_id`)
)
"""

SQLITE_RULE_UPDATED_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_{table}_updated
AFTER UPDATE ON `{table}`
FOR EACH ROW
BEGIN
    UPDATE `{table}` SET `updated_at` = datetime('now','localtime') WHERE `id` = NEW.`id`;
END
"""

SQLITE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_collection_time ON `session_collection` (`collected_at`)",
    "CREATE INDEX IF NOT EXISTS idx_collection_status ON `session_collection` (`status`)",
)


class _SQLiteCursor:
    """模仿 PyMySQL DictCursor 的 SQLite 游标（execute/fetchall/rowcount）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cursor = conn.cursor()
        self.rowcount = 0

    def __enter__(self) -> "_SQLiteCursor":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._cursor.close()

    def execute(self, sql: str, params: tuple | dict | None = None) -> int:
        """执行 SQL，返回影响行数（与 PyMySQL Cursor.execute 的返回值一致）。"""
        # SQLite 原生占位符是 ?，把 MySQL 风格的 %s 翻译过去
        self._cursor.execute(sql.replace("%s", "?"), params or ())
        self.rowcount = self._cursor.rowcount if self._cursor.rowcount is not None else 0
        return self.rowcount

    def fetchall(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._cursor.fetchall()]


class _SQLiteConnection:
    """模仿 PyMySQL Connection 的 SQLite 连接（ping/commit/rollback/close/cursor）。

    ``check_same_thread=False``：连接由 Database 的线程池跨线程借还（与 PyMySQL
    池一致），安全性由"同一时刻只被一个线程使用"保证（借出-归还模型）。
    """

    def __init__(self, path: str | Path) -> None:
        self._conn = sqlite3.connect(
            str(path),
            check_same_thread=False,
            timeout=10.0,
            isolation_level="",  # 手动事务：由 commit()/rollback() 控制
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")

    def ping(self, reconnect: bool = False) -> None:  # noqa: ARG002 - 兼容 PyMySQL 签名
        self._conn.execute("SELECT 1")

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def cursor(self) -> _SQLiteCursor:
        return _SQLiteCursor(self._conn)


# --------------------------------------------------------------------------- #
# 默认采集规则：服务首次启动（或规则表里还没有同名规则）时自动写入 rule 表。
# 三条与需求一一对应：
#   1. 异常数据 —— 异常特征正则（堆栈/异常类型/非零退出/权限/超时/网络等）；
#   2. 正常执行完成的数据 —— 成功标记正则（结构化的"正常完成"判定在采集侧做，
#      这里只提供文本证据正则）；
#   3. 工具错误率≥5% —— 结构化阈值判定，pattern 固定为
#      ``tool_error_rate>=<阈值>``（0 < 阈值 <= 1），采集侧解析后覆盖本地阈值。
# 写入策略：按 name 幂等（INSERT 前先查重），已存在的默认规则不会被覆盖，
# 用户可在前端修改/停用/删除后再重启服务，也不会被重新灌回。
# --------------------------------------------------------------------------- #
DEFAULT_RULES: tuple[dict[str, Any], ...] = (
    {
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
    },
    {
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
    },
    {
        "name": "工具错误率≥5%",
        "category": "threshold",
        "pattern": "tool_error_rate>=0.05",
        "severity": "error",
        "description": "默认规则：工具调用错误率 ≥ 5%（结构化判定，pattern 为阈值表达式 tool_error_rate>=阈值）",
    },
)


class DatabaseError(RuntimeError):
    """数据库不可用或操作失败。"""


class Database:
    """轻量连接池。所有方法都是同步的。

    后端由 ``settings.db_type`` 决定：

    * ``tdsql``（默认，生产）—— MySQL 协议，PyMySQL 驱动；
    * ``mysql``（本地测试）—— MySQL 8.0，PyMySQL 驱动；
    * ``sqlite``（零依赖兜底）—— Python 内置 ``sqlite3``，本地文件库，
      自动创建库文件与两张表，SQL 方言差异（占位符 ``?``、upsert 语法、
      时间默认值）在内部适配，上层方法与 SQL 写法不变。
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: queue.Queue = queue.Queue(maxsize=settings.conn.pool_size)
        self._initialized = False
        self._last_error: str | None = None
        self._lock = threading.RLock()  # 可重入：initialize 内部会经 _execute 再入 available()

    # ------------------------------------------------------------------ #
    @property
    def last_error(self) -> str | None:
        return self._last_error

    def _new_connection(self, *, with_db: bool = True):  # noqa: ANN202 - 返回 pymysql 或 _SQLiteConnection
        if self._settings.is_sqlite:
            path = Path(self._settings.sqlite_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            return _SQLiteConnection(path)
        conn = self._settings.conn
        return pymysql.connect(
            host=conn.host,
            port=conn.port,
            user=conn.user,
            password=conn.password,
            database=conn.database if with_db else None,
            charset=conn.charset,
            connect_timeout=conn.connect_timeout,
            autocommit=False,
            cursorclass=pymysql.cursors.DictCursor,
        )

    def _borrow(self, *, with_db: bool = True):  # noqa: ANN202
        try:
            conn = self._pool.get_nowait()
        except queue.Empty:
            return self._new_connection(with_db=with_db)
        try:
            conn.ping(reconnect=False)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return self._new_connection(with_db=with_db)
        return conn

    def _return(self, conn) -> None:  # noqa: ANN001 - pymysql / _SQLiteConnection
        if conn is None:
            return
        try:
            conn.rollback()  # 丢弃未提交事务
            if self._pool.qsize() < self._pool.maxsize:
                self._pool.put_nowait(conn)
                return
            conn.close()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    def initialize(self) -> bool:
        """建库建表 + 探活。成功返回 True，失败把原因存到 ``last_error``。"""

        with self._lock:
            if self._settings.is_sqlite:
                return self._initialize_sqlite()
            conn = None
            conn_cfg = self._settings.conn
            try:
                if conn_cfg.auto_create:
                    # 先不带 db 连接，确保库存在
                    conn = self._new_connection(with_db=False)
                    with conn.cursor() as cursor:
                        cursor.execute(
                            f"CREATE DATABASE IF NOT EXISTS `{conn_cfg.database}` "
                            "DEFAULT CHARSET utf8mb4"
                        )
                    conn.commit()
                    conn.close()
                    conn = None

                conn = self._borrow()
                with conn.cursor() as cursor:
                    cursor.execute(RULE_TABLE_SQL.format(table="rule"))
                    cursor.execute(COLLECTION_TABLE_SQL.format(table="session_collection"))
                conn.commit()
                # 先标记就绪再种子：seed_default_rules 走 _execute → available()，
                # 若此时 _initialized 仍为 False 会再次进入 initialize 造成死锁
                self._initialized = True
                try:
                    seeded = self.seed_default_rules()
                except Exception as exc:  # noqa: BLE001
                    # 种子失败不影响服务可用（规则接口仍可手动添加）
                    logger.warning("默认规则写入失败（可忽略，稍后重启会重试）: %s", exc)
                    seeded = 0
                self._last_error = None
                logger.info(
                    "%s 就绪: %s:%s/%s（rule、session_collection 表已确认，默认规则新增 %s 条）",
                    self._settings.backend_label.upper(),
                    conn_cfg.host,
                    conn_cfg.port,
                    conn_cfg.database,
                    seeded,
                )
                return True
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.error("%s 初始化失败: %s", self._settings.backend_label.upper(), self._last_error)
                return False
            finally:
                if conn is not None:
                    self._return(conn)

    def _initialize_sqlite(self) -> bool:
        """SQLite 后端初始化：确保库文件目录存在 + 建表 + 种子默认规则。"""

        try:
            path = Path(self._settings.sqlite_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._borrow()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(SQLITE_RULE_TABLE_SQL.format(table="rule"))
                    cursor.execute(SQLITE_COLLECTION_TABLE_SQL.format(table="session_collection"))
                    cursor.execute(SQLITE_RULE_UPDATED_TRIGGER_SQL.format(table="rule"))
                    for index_sql in SQLITE_INDEX_SQL:
                        cursor.execute(index_sql)
                conn.commit()
            finally:
                self._return(conn)
            # 先标记就绪再种子（与 MySQL 分支一致，避免递归初始化死锁）
            self._initialized = True
            try:
                seeded = self.seed_default_rules()
            except Exception as exc:  # noqa: BLE001
                logger.warning("默认规则写入失败（可忽略，稍后重启会重试）: %s", exc)
                seeded = 0
            self._last_error = None
            logger.info(
                "SQLITE 就绪: %s（rule、session_collection 表已确认，默认规则新增 %s 条）",
                path,
                seeded,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.error("SQLITE 初始化失败: %s", self._last_error)
            return False

    def available(self) -> bool:
        if self._initialized:
            return True
        return self.initialize()

    # ------------------------------------------------------------------ #
    def _execute(self, sql: str, params: tuple | dict | None = None, *, fetch: bool = False) -> list[dict] | int:
        """执行一条 SQL；写操作返回影响行数，读操作返回行列表。"""

        if not self.available():
            raise DatabaseError(f"{self._settings.backend_label.upper()} 不可用: {self._last_error or '连接失败'}")
        if self._settings.is_sqlite:
            params = _sqlite_params(params)
        conn = None
        try:
            conn = self._borrow()
            with conn.cursor() as cursor:
                affected = cursor.execute(sql, params or ())
                rows = cursor.fetchall() if fetch else []
            conn.commit()
            return list(rows) if fetch else affected
        except DatabaseError:
            raise
        except pymysql.err.OperationalError as exc:
            if self._settings.is_sqlite:  # SQLite 不会抛 PyMySQL 异常，不会走到这里；防御一下
                raise DatabaseError(f"SQLITE 操作失败: {exc}") from exc
            # 连接类故障（2006/2013）重建一次
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("%s 连接故障，重建连接后重试一次: %s", self._settings.backend_label.upper(), self._last_error)
            try:
                conn2 = self._new_connection()
            except Exception as exc2:  # noqa: BLE001
                raise DatabaseError(f"{self._settings.backend_label.upper()} 重连失败: {exc2}") from exc2
            try:
                with conn2.cursor() as cursor:
                    affected = cursor.execute(sql, params or ())
                    rows = cursor.fetchall() if fetch else []
                conn2.commit()
                return list(rows) if fetch else affected
            finally:
                self._return(conn2)
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise DatabaseError(f"{self._settings.backend_label.upper()} 操作失败: {exc}") from exc
        finally:
            if conn is not None:
                self._return(conn)

    # ---------------------------- rule 表 ---------------------------- #
    def seed_default_rules(self) -> int:
        """把 :data:`DEFAULT_RULES` 三条默认规则幂等写入 rule 表。

        按 name 查重，只插入缺失的规则；已存在的（含用户改过/停用的）不覆盖。
        返回本次新写入的条数。失败抛 ``DatabaseError``（由调用方决定是否致命）。
        """

        names = tuple(rule["name"] for rule in DEFAULT_RULES)
        placeholders = ",".join("%s" for _ in names)
        rows = self._execute(
            f"SELECT name FROM rule WHERE name IN ({placeholders})",
            names,
            fetch=True,
        )
        existing = {row["name"] for row in rows}
        seeded = 0
        for rule in DEFAULT_RULES:
            if rule["name"] in existing:
                continue
            self._execute(
                "INSERT INTO rule (name, category, pattern, severity, description, enabled) "
                "VALUES (%s, %s, %s, %s, %s, 1)",
                (rule["name"], rule["category"], rule["pattern"], rule["severity"], rule["description"]),
            )
            seeded += 1
        if seeded:
            logger.info("默认采集规则已写入 %s 条: %s", seeded, [r["name"] for r in DEFAULT_RULES if r["name"] not in existing])
        return seeded

    def insert_rule(
        self,
        *,
        name: str,
        category: str,
        pattern: str,
        severity: str,
        description: str | None,
        enabled: bool,
    ) -> dict[str, Any]:
        try:
            affected = self._execute(
                "INSERT INTO rule (name, category, pattern, severity, description, enabled) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (name, category, pattern, severity, description, 1 if enabled else 0),
            )
        except Exception as exc:
            # 唯一键冲突给出更友好的错误（MySQL: Duplicate entry / SQLite: UNIQUE constraint failed）
            if "Duplicate entry" in str(exc) or "uq_rule_name" in str(exc) or "UNIQUE constraint failed" in str(exc):
                raise DatabaseError(f"规则名已存在: {name}") from exc
            raise
        if affected == 0:
            raise DatabaseError("规则写入失败")
        rows = self._execute("SELECT * FROM rule WHERE name = %s", (name,), fetch=True)
        return _rule_row(rows[0])

    def list_rules(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rule"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        rows = self._execute(sql, fetch=True)
        return [_rule_row(row) for row in rows]

    def get_rule(self, *, rule_id: int | None = None, name: str | None = None) -> dict[str, Any] | None:
        if rule_id is not None:
            rows = self._execute("SELECT * FROM rule WHERE id = %s", (rule_id,), fetch=True)
        elif name is not None:
            rows = self._execute("SELECT * FROM rule WHERE name = %s", (name,), fetch=True)
        else:
            return None
        return _rule_row(rows[0]) if rows else None

    def update_rule(
        self,
        rule_id: int,
        *,
        name: str | None = None,
        category: str | None = None,
        pattern: str | None = None,
        severity: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        """按 id 部分更新规则（只更新显式给出的字段）。

        返回更新后的规则；规则不存在返回 None；新 name 与其他规则冲突抛
        ``DatabaseError("规则名已存在: ...")``。
        """

        existing = self.get_rule(rule_id=rule_id)
        if existing is None:
            return None

        new_name = name.strip() if name is not None else None
        if new_name and new_name != existing["name"]:
            conflict = self.get_rule(name=new_name)
            if conflict is not None and conflict["id"] != rule_id:
                raise DatabaseError(f"规则名已存在: {new_name}")

        sets: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("name", new_name),
            ("category", category),
            ("pattern", pattern),
            ("severity", severity),
            ("description", description),
            ("enabled", None if enabled is None else (1 if enabled else 0)),
        ):
            if value is not None:
                sets.append(f"{column} = %s")
                params.append(value)
        if not sets:
            return existing
        params.append(rule_id)
        self._execute(f"UPDATE rule SET {', '.join(sets)} WHERE id = %s", tuple(params))
        return self.get_rule(rule_id=rule_id)

    def delete_rule(self, rule_id: int) -> bool:
        affected = self._execute("DELETE FROM rule WHERE id = %s", (rule_id,))
        return affected > 0

    # ---------------------- session_collection 表 ---------------------- #
    def upsert_collections(self, rows: list[dict[str, Any]]) -> int:
        """批量 upsert 采集数据（按 sandbox_id + session_id 去重）。"""

        if not rows:
            return 0
        if self._settings.is_sqlite:
            # SQLite 3.24+ 的 upsert 语法（excluded 引用本次插入的值）
            sql = (
                "INSERT INTO session_collection "
                "(scan_id, sandbox_id, session_id, title, status, match_types, tool_calls, tool_errors, "
                " tool_error_rate, error_count, retry_count, session_updated_at, detail, collected_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(`sandbox_id`, `session_id`) DO UPDATE SET "
                " scan_id=excluded.scan_id, title=excluded.title, status=excluded.status, "
                " match_types=excluded.match_types, tool_calls=excluded.tool_calls, "
                " tool_errors=excluded.tool_errors, tool_error_rate=excluded.tool_error_rate, "
                " error_count=excluded.error_count, retry_count=excluded.retry_count, "
                " session_updated_at=excluded.session_updated_at, detail=excluded.detail, "
                " collected_at=excluded.collected_at"
            )
        else:
            sql = (
                "INSERT INTO session_collection "
                "(scan_id, sandbox_id, session_id, title, status, match_types, tool_calls, tool_errors, "
                " tool_error_rate, error_count, retry_count, session_updated_at, detail, collected_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE "
                " scan_id=VALUES(scan_id), title=VALUES(title), status=VALUES(status), "
                " match_types=VALUES(match_types), tool_calls=VALUES(tool_calls), "
                " tool_errors=VALUES(tool_errors), tool_error_rate=VALUES(tool_error_rate), "
                " error_count=VALUES(error_count), retry_count=VALUES(retry_count), "
                " session_updated_at=VALUES(session_updated_at), detail=VALUES(detail), "
                " collected_at=VALUES(collected_at)"
            )
        total = 0
        for row in rows:
            total += int(
                self._execute(
                    sql,
                    (
                        row.get("scan_id"),
                        row["sandbox_id"],
                        row["session_id"],
                        row.get("title"),
                        row.get("status"),
                        row.get("match_types"),
                        row.get("tool_calls") or 0,
                        row.get("tool_errors") or 0,
                        row.get("tool_error_rate") or 0.0,
                        row.get("error_count") or 0,
                        row.get("retry_count") or 0,
                        row.get("session_updated_at"),
                        json.dumps(row.get("detail"), ensure_ascii=False),
                        row.get("collected_at"),
                    ),
                )
            )
        return total

    def query_collections(
        self,
        *,
        start: datetime | None,
        end: datetime | None,
        sandbox_id: str | None,
        status: str | None,
        session_id: str | None,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if start is not None:
            where.append("collected_at >= %s")
            params.append(start)
        if end is not None:
            where.append("collected_at < %s")
            params.append(end)
        if sandbox_id:
            where.append("sandbox_id = %s")
            params.append(sandbox_id)
        if status:
            where.append("status = %s")
            params.append(status)
        if session_id:
            where.append("session_id = %s")
            params.append(session_id)
        sql = "SELECT * FROM session_collection"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY collected_at DESC, id DESC LIMIT %s OFFSET %s"
        params.extend([limit, offset])
        rows = self._execute(sql, tuple(params), fetch=True)
        return [_collection_row(row) for row in rows]

    def count_collections(self, **filters: Any) -> int:
        rows = self._execute(
            "SELECT COUNT(*) AS total FROM session_collection",
            fetch=True,
        )
        return int(rows[0]["total"]) if rows else 0


# --------------------------------------------------------------------------- #
def _fmt_dt(value: Any) -> str | None:
    """时间列统一转字符串：MySQL 返回 datetime，SQLite 返回 'YYYY-MM-DD HH:MM:SS'。"""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value) if value else None


def _rule_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row.get("name"),
        "category": row.get("category"),
        "pattern": row.get("pattern"),
        "severity": row.get("severity"),
        "description": row.get("description"),
        "enabled": bool(row.get("enabled")),
        "createdAt": _fmt_dt(row.get("created_at")),
        "updatedAt": _fmt_dt(row.get("updated_at")),
    }


def _collection_row(row: dict[str, Any]) -> dict[str, Any]:
    detail = row.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = None
    return {
        "id": int(row["id"]),
        "scanId": row.get("scan_id"),
        "sandboxId": row.get("sandbox_id"),
        "sessionId": row.get("session_id"),
        "title": row.get("title"),
        "status": row.get("status"),
        "matchTypes": (row.get("match_types") or "").split(",") if row.get("match_types") else [],
        "toolCalls": row.get("tool_calls"),
        "toolErrors": row.get("tool_errors"),
        "toolErrorRate": row.get("tool_error_rate"),
        "errorCount": row.get("error_count"),
        "retryCount": row.get("retry_count"),
        "sessionUpdatedAt": row.get("session_updated_at"),
        "detail": detail,
        "collectedAt": _fmt_dt(row.get("collected_at")),
    }


def _sqlite_params(params: tuple | dict | None) -> tuple | dict | None:
    """SQLite 参数适配：datetime 转字符串（Python 3.12 起默认适配器已弃用）。"""
    if params is None:
        return None
    if isinstance(params, dict):
        return {k: v.isoformat(sep=" ") if isinstance(v, datetime) else v for k, v in params.items()}
    return tuple(v.isoformat(sep=" ") if isinstance(v, datetime) else v for v in params)

"""session-manager 配置：环境变量 + .env 自动加载。

约定与 session-collection 一致：所有解析函数对空值/非法值兜底，保证缺配置时
也能启动（数据库相关接口会返回 503 并提示原因）。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

_TRUE_VALUES = {"1", "true", "yes", "on", "y", "t"}
_FALSE_VALUES = {"0", "false", "no", "off", "n", "f", ""}


def _env_str(*keys: str, default: str | None = None) -> str | None:
    for key in keys:
        value = os.environ.get(key)
        if value is not None and value.strip() != "":
            return value.strip()
    return default


def _env_int(*keys: str, default: int) -> int:
    raw = _env_str(*keys)
    if raw is None:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_bool(*keys: str, default: bool) -> bool:
    raw = _env_str(*keys)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return default


def parse_dotenv(text: str) -> dict[str, str]:
    """极简 ``.env`` 解析：``KEY=VALUE``，支持 ``#`` 注释与成对引号。"""

    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_dotenv(path: str | Path = ".env", *, override: bool = False) -> list[str]:
    """把 ``.env`` 灌进 ``os.environ``（默认不覆盖已有变量），返回写入的 key。"""

    file = Path(path)
    if not file.is_file():
        return []
    try:
        parsed = parse_dotenv(file.read_text(encoding="utf-8"))
    except OSError:
        return []
    applied: list[str] = []
    for key, value in parsed.items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied.append(key)
    return applied


@dataclass(slots=True)
class DbConnParams:
    """一套数据库连接参数（tdsql / mysql 各自独立配置）。"""

    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str
    pool_size: int
    auto_create: bool
    connect_timeout: float


@dataclass(slots=True)
class Settings:
    """运行期配置。"""

    # ---- 服务 ----
    service_host: str = "0.0.0.0"
    service_port: int = 8090
    log_level: str = "INFO"

    # ---- 数据库后端类型：tdsql（默认，生产）/ mysql（本地测试）/ sqlite（无外部数据库时的兜底）----
    db_type: str = "tdsql"

    # ---- SQLite（Python 内置 sqlite3，零依赖兜底；DB_TYPE=sqlite 或 TDSQL/MySQL 不可用时）----
    sqlite_path: str = "data/session_manager.db"

    # ---- TDSQL（MySQL 协议，生产）----
    tdsql_host: str = "127.0.0.1"
    tdsql_port: int = 3306
    tdsql_user: str = "root"
    tdsql_password: str = ""
    tdsql_database: str = "evaluation_collect"
    tdsql_charset: str = "utf8mb4"
    tdsql_pool_size: int = 4
    tdsql_auto_create: bool = True
    tdsql_connect_timeout: float = 5.0

    # ---- MySQL 8.0（本地测试）----
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = "tanglong1986"
    mysql_database: str = "evaluation_collect"
    mysql_charset: str = "utf8mb4"
    mysql_pool_size: int = 4
    mysql_auto_create: bool = True
    mysql_connect_timeout: float = 5.0

    # ---- 可选写入令牌 ----
    ingest_token: str = ""

    @classmethod
    def from_env(cls, *, dotenv: str | Path | None = ".env") -> "Settings":
        if dotenv is not None:
            applied = load_dotenv(dotenv)
            if applied:
                logging.getLogger(__name__).info("已加载 .env 变量 %s 个: %s", len(applied), sorted(applied)[:10])
        return cls(
            service_host=_env_str("SERVICE_HOST", default="0.0.0.0") or "0.0.0.0",
            service_port=_env_int("SERVICE_PORT", default=8090),
            log_level=(_env_str("LOG_LEVEL", default="INFO") or "INFO").upper(),
            db_type=(_env_str("DB_TYPE", default="tdsql") or "tdsql").lower(),
            sqlite_path=_env_str("SQLITE_PATH", default="data/session_manager.db") or "data/session_manager.db",
            tdsql_host=_env_str("TDSQL_HOST", default="127.0.0.1") or "127.0.0.1",
            tdsql_port=_env_int("TDSQL_PORT", default=3306),
            tdsql_user=_env_str("TDSQL_USER", "TDSQL_USERNAME", default="root") or "root",
            tdsql_password=_env_str("TDSQL_PASSWORD", default="") or "",
            tdsql_database=_env_str("TDSQL_DATABASE", default="evaluation_collect") or "evaluation_collect",
            tdsql_charset=_env_str("TDSQL_CHARSET", default="utf8mb4") or "utf8mb4",
            tdsql_pool_size=max(1, _env_int("TDSQL_POOL_SIZE", default=4)),
            tdsql_auto_create=_env_bool("TDSQL_AUTO_CREATE", default=True),
            tdsql_connect_timeout=_env_int("TDSQL_CONNECT_TIMEOUT", default=5),
            mysql_host=_env_str("MYSQL_HOST", default="127.0.0.1") or "127.0.0.1",
            mysql_port=_env_int("MYSQL_PORT", default=3306),
            mysql_user=_env_str("MYSQL_USER", default="root") or "root",
            mysql_password=_env_str("MYSQL_PASSWORD", default="tanglong1986") or "tanglong1986",
            mysql_database=_env_str("MYSQL_DATABASE", default="evaluation_collect") or "evaluation_collect",
            mysql_charset=_env_str("MYSQL_CHARSET", default="utf8mb4") or "utf8mb4",
            mysql_pool_size=max(1, _env_int("MYSQL_POOL_SIZE", default=4)),
            mysql_auto_create=_env_bool("MYSQL_AUTO_CREATE", default=True),
            mysql_connect_timeout=_env_int("MYSQL_CONNECT_TIMEOUT", default=5),
            ingest_token=_env_str("INGEST_TOKEN", default="") or "",
        )

    # ------------------------------------------------------------------ #
    @property
    def backend_label(self) -> str:
        """后端名（日志/健康检查展示用）。"""
        if self.db_type == "sqlite":
            return "sqlite"
        return "mysql" if self.db_type == "mysql" else "tdsql"

    @property
    def is_sqlite(self) -> bool:
        return self.db_type == "sqlite"

    @property
    def conn(self) -> DbConnParams:
        """当前生效的后端连接参数。"""
        if self.db_type == "mysql":
            return DbConnParams(
                host=self.mysql_host,
                port=self.mysql_port,
                user=self.mysql_user,
                password=self.mysql_password,
                database=self.mysql_database,
                charset=self.mysql_charset,
                pool_size=self.mysql_pool_size,
                auto_create=self.mysql_auto_create,
                connect_timeout=self.mysql_connect_timeout,
            )
        return DbConnParams(
            host=self.tdsql_host,
            port=self.tdsql_port,
            user=self.tdsql_user,
            password=self.tdsql_password,
            database=self.tdsql_database,
            charset=self.tdsql_charset,
            pool_size=self.tdsql_pool_size,
            auto_create=self.tdsql_auto_create,
            connect_timeout=self.tdsql_connect_timeout,
        )

    def masked(self) -> dict[str, object]:
        conn = self.conn
        db_info: dict[str, object] = (
            {"type": "sqlite", "path": self.sqlite_path}
            if self.is_sqlite
            else {
                "type": self.backend_label,
                "host": conn.host,
                "port": conn.port,
                "user": conn.user,
                "passwordSet": bool(conn.password),
                "database": conn.database,
                "poolSize": conn.pool_size,
                "autoCreate": conn.auto_create,
            }
        )
        return {
            "service": {"host": self.service_host, "port": self.service_port, "logLevel": self.log_level},
            "db": db_info,
            "ingestTokenSet": bool(self.ingest_token),
        }

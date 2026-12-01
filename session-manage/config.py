"""session-manage 配置读取。

优先级（从高到低）：命令行覆盖 > 进程环境变量 > .env > config.ini > 代码默认值。
默认数据库是 TDSQL；本地调试可用 `python app.py --sqlite` 或 `DB_DRIVER=sqlite python app.py`。
"""

from __future__ import annotations

import configparser
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

_TRUE_VALUES = {"1", "true", "yes", "on", "y", "t"}
_FALSE_VALUES = {"0", "false", "no", "off", "n", "f", ""}

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.ini"

# config.ini 的分段短键 → 环境变量名；也允许在任意分段直接写完整环境变量名。
_SECTION_KEYS: dict[str, dict[str, str]] = {
    "server": {
        "host": "SERVICE_HOST",
        "port": "SERVICE_PORT",
        "log_level": "LOG_LEVEL",
    },
    "database": {
        "driver": "DB_DRIVER",
        "host": "TDSQL_HOST",
        "port": "TDSQL_PORT",
        "user": "TDSQL_USER",
        "password": "TDSQL_PASSWORD",
        "database": "TDSQL_DATABASE",
        "charset": "TDSQL_CHARSET",
        "ssl": "TDSQL_SSL",
        "pool_size": "DB_POOL_SIZE",
        "sqlite_path": "SQLITE_PATH",
    },
}
_KNOWN_ENV_KEYS = {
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
}


# ---------------------------------------------------------------------- #
# .env / config.ini 解析
# ---------------------------------------------------------------------- #
def parse_dotenv(text: str) -> dict[str, str]:
    """极简 .env 解析：支持注释、export 前缀和成对引号。"""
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


def load_config_file(path: str | Path | None = None) -> dict[str, str]:
    """读取 ini 配置文件，返回键为环境变量名的字典；文件不存在返回空字典。"""
    file = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not file.is_file():
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with file.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, configparser.Error) as exc:
        raise RuntimeError(f"读取配置文件 {file} 失败: {exc}") from exc

    values: dict[str, str] = {}
    for section in parser.sections():
        mapping = _SECTION_KEYS.get(section.lower(), {})
        for key, value in parser.items(section):
            env_key = mapping.get(key.lower())
            if env_key is None and key.strip().upper() in _KNOWN_ENV_KEYS:
                env_key = key.strip().upper()
            if env_key is None:
                logging.getLogger(__name__).debug("配置文件忽略未知键 %s.%s", section, key)
                continue
            values[env_key] = (value or "").strip()
    return values


# ---------------------------------------------------------------------- #
# 取值辅助（命令行 > env > ini > 默认）
# ---------------------------------------------------------------------- #
def _value(
    key: str,
    config: Mapping[str, str],
    overrides: Mapping[str, Any],
    default: str = "",
) -> str:
    if key in overrides and overrides[key] is not None:
        return str(overrides[key]).strip()
    env_value = os.environ.get(key)
    if env_value is not None and env_value.strip() != "":
        return env_value.strip()
    config_value = config.get(key)
    if config_value is not None and config_value != "":
        return config_value.strip()
    return default


def _as_int(raw: str, default: int) -> int:
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _as_bool(raw: str, default: bool) -> bool:
    text = raw.lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return default


# ---------------------------------------------------------------------- #
# Settings
# ---------------------------------------------------------------------- #
@dataclass(slots=True)
class Settings:
    service_host: str = "0.0.0.0"
    service_port: int = 8091
    log_level: str = "INFO"
    db_driver: str = "tdsql"
    sqlite_path: Path = Path("data/manage.db")
    tdsql_host: str = ""
    tdsql_port: int = 3306
    tdsql_user: str = ""
    tdsql_password: str = ""
    tdsql_database: str = ""
    tdsql_charset: str = "utf8mb4"
    tdsql_ssl: bool = False
    db_pool_size: int = 4
    config_path: Path = DEFAULT_CONFIG_PATH

    @classmethod
    def from_env(
        cls,
        *,
        dotenv: str | Path | None = ".env",
        config_path: str | Path | None = None,
        overrides: Mapping[str, Any] | None = None,
    ) -> "Settings":
        """按优先级装配配置。

        :param dotenv: .env 文件路径，None 表示不读取
        :param config_path: ini 配置文件路径，None 表示用 MANAGE_CONFIG 环境变量或同目录 config.ini
        :param overrides: 最高优先级覆盖（来自命令行），键为环境变量名
        """
        if dotenv is not None:
            applied = load_dotenv(dotenv)
            if applied:
                logging.getLogger(__name__).info("已加载 .env 变量 %d 个", len(applied))

        resolved_path = Path(
            config_path
            or os.environ.get("MANAGE_CONFIG", "")
            or DEFAULT_CONFIG_PATH
        )
        config = load_config_file(resolved_path)
        overrides = dict(overrides or {})

        def pick(key: str, default: str = "") -> str:
            return _value(key, config, overrides, default)

        driver = pick("DB_DRIVER", "tdsql").lower()
        if driver not in ("sqlite", "tdsql"):
            logging.getLogger(__name__).warning("未知 DB_DRIVER=%s，回退 tdsql", driver)
            driver = "tdsql"

        return cls(
            service_host=pick("SERVICE_HOST", "0.0.0.0"),
            service_port=_as_int(pick("SERVICE_PORT"), 8091),
            log_level=(pick("LOG_LEVEL", "INFO") or "INFO").upper(),
            db_driver=driver,
            sqlite_path=Path(pick("SQLITE_PATH", "data/manage.db")),
            tdsql_host=pick("TDSQL_HOST"),
            tdsql_port=_as_int(pick("TDSQL_PORT"), 3306),
            tdsql_user=pick("TDSQL_USER"),
            tdsql_password=pick("TDSQL_PASSWORD"),
            tdsql_database=pick("TDSQL_DATABASE"),
            tdsql_charset=pick("TDSQL_CHARSET", "utf8mb4") or "utf8mb4",
            tdsql_ssl=_as_bool(pick("TDSQL_SSL"), False),
            db_pool_size=max(1, _as_int(pick("DB_POOL_SIZE"), 4)),
            config_path=resolved_path,
        )

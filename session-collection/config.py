"""session-collection 配置读取：纯标准库，环境变量优先，其次 .env。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

_TRUE_VALUES = {"1", "true", "yes", "on", "y", "t"}
_FALSE_VALUES = {"0", "false", "no", "off", "n", "f", ""}


def parse_dotenv(text: str) -> dict[str, str]:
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


def _env_str(*keys: str, default: str = "") -> str:
    for key in keys:
        value = os.environ.get(key)
        if value is not None and value.strip() != "":
            return value.strip()
    return default


def _env_int(*keys: str, default: int) -> int:
    raw = _env_str(*keys)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_float(*keys: str, default: float) -> float:
    raw = _env_str(*keys)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(*keys: str, default: bool) -> bool:
    raw = _env_str(*keys)
    # 未设置（空串）时必须返回默认值，不能当作 false：
    # 否则 AGENT_AUTH_BOOTSTRAP / DEDUP_BY_UPDATED 等默认 true 的配置会被静默关掉。
    if not raw:
        return default
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return default


@dataclass(slots=True)
class Settings:
    service_host: str = "0.0.0.0"
    service_port: int = 8081
    log_level: str = "INFO"
    sandbox_id: str = ""
    user_id: str = ""

    agent_base_url: str = "http://127.0.0.1:4096"
    agent_username: str = "opencode"
    agent_password: str = ""
    agent_token: str = ""
    agent_auth_bootstrap: bool = True
    # 自举接口 401/403/404 时，读本机 testagent 进程环境变量里的 OPENCODE_SERVER_PASSWORD
    agent_auth_process_lookup: bool = True
    agent_auth_path: str = "/testagent/server/auth"
    agent_directory: str = ""
    agent_timeout_seconds: float = 30.0
    agent_retries: int = 3

    manage_base_url: str = "http://127.0.0.1:8091"
    manage_timeout_seconds: float = 10.0
    manage_retries: int = 3

    rule_poll_seconds: int = 60
    scan_interval_seconds: int = 3600
    scan_on_start: bool = False
    lookback_hours: int = 24
    overlap_seconds: int = 300
    export_concurrency: int = 4

    text_scan_limit: int = 100_000
    max_coords_per_rule: int = 50
    store_batch_size: int = 200
    max_backfill_hours: int = 168
    scan_user_text: bool = True
    scan_reasoning: bool = True
    scan_tool_input: bool = True
    scan_synthetic: bool = True
    dedup_by_updated: bool = True
    state_dir: Path = Path("data")

    @classmethod
    def from_env(cls, *, dotenv: str | Path | None = ".env", validate: bool = True) -> "Settings":
        if dotenv is not None:
            applied = load_dotenv(dotenv)
            if applied:
                logging.getLogger(__name__).info("已加载 .env 变量 %d 个", len(applied))
        sandbox_id = _env_str("TESTAGENT_CLOUD_SERVICE_ID").strip()
        user_id = _env_str("TESTAGENT_CLOUD_SERVICE_USER").strip()
        if validate:
            if not sandbox_id:
                raise SystemExit("TESTAGENT_CLOUD_SERVICE_ID 未配置")
            if not user_id:
                raise SystemExit("TESTAGENT_CLOUD_SERVICE_USER 未配置")
        return cls(
            service_host=_env_str("SERVICE_HOST", default="0.0.0.0"),
            service_port=_env_int("SERVICE_PORT", default=8081),
            log_level=(_env_str("LOG_LEVEL", default="INFO") or "INFO").upper(),
            sandbox_id=sandbox_id,
            user_id=user_id,
            agent_base_url=_env_str("AGENT_BASE_URL", default="http://127.0.0.1:4096"),
            agent_username=_env_str("AGENT_USERNAME", default="opencode") or "opencode",
            agent_password=_env_str("AGENT_PASSWORD", "OPENCODE_SERVER_PASSWORD"),
            agent_token=_env_str("AGENT_TOKEN", "AGENT_AUTH_TOKEN"),
            agent_auth_bootstrap=_env_bool("AGENT_AUTH_BOOTSTRAP", default=True),
            agent_auth_process_lookup=_env_bool("AGENT_AUTH_PROCESS_LOOKUP", default=True),
            agent_auth_path=_env_str("AGENT_AUTH_PATH", default="/testagent/server/auth")
            or "/testagent/server/auth",
            agent_directory=_env_str("AGENT_DIRECTORY"),
            agent_timeout_seconds=_env_float("AGENT_TIMEOUT_SECONDS", default=30.0),
            agent_retries=max(1, _env_int("AGENT_RETRIES", default=3)),
            manage_base_url=_env_str("MANAGE_BASE_URL", default="http://127.0.0.1:8091"),
            manage_timeout_seconds=_env_float("MANAGE_TIMEOUT_SECONDS", default=10.0),
            manage_retries=max(1, _env_int("MANAGE_RETRIES", default=3)),
            rule_poll_seconds=max(5, _env_int("RULE_POLL_SECONDS", default=60)),
            scan_interval_seconds=max(60, _env_int("SCAN_INTERVAL_SECONDS", default=3600)),
            scan_on_start=_env_bool("SCAN_ON_START", default=False),
            lookback_hours=max(1, _env_int("LOOKBACK_HOURS", default=24)),
            overlap_seconds=max(0, _env_int("OVERLAP_SECONDS", default=300)),
            export_concurrency=max(1, _env_int("EXPORT_CONCURRENCY", default=4)),
            text_scan_limit=max(1, _env_int("TEXT_SCAN_LIMIT", default=100_000)),
            max_coords_per_rule=max(1, _env_int("MAX_COORDS_PER_RULE", default=50)),
            store_batch_size=max(1, _env_int("STORE_BATCH_SIZE", default=200)),
            max_backfill_hours=max(1, _env_int("MAX_BACKFILL_HOURS", default=168)),
            scan_user_text=_env_bool("SCAN_USER_TEXT", default=True),
            scan_reasoning=_env_bool("SCAN_REASONING", default=True),
            scan_tool_input=_env_bool("SCAN_TOOL_INPUT", default=True),
            scan_synthetic=_env_bool("SCAN_SYNTHETIC", default=True),
            dedup_by_updated=_env_bool("DEDUP_BY_UPDATED", default=True),
            state_dir=Path(_env_str("STATE_DIR", default="data") or "data"),
        )

"""服务配置：全部来自环境变量，不依赖额外配置库。

变量清单见仓库根目录 ``.env.example``。所有解析函数都对空值/非法值做了兜底，
保证服务在缺少配置时也能启动（降级为 dry-run 或跳过不可用的步骤）。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

_TRUE_VALUES = {"1", "true", "yes", "on", "y", "t"}
_FALSE_VALUES = {"0", "false", "no", "off", "n", "f", ""}

# 沙箱 ID 的候选环境变量，按优先级从高到低。
# 最后两项是平台注入到 testagent 子进程环境里的实例标识（本地 mock 环境常见
# TESTAGENT_SAP_ID，如 mock-sap-id-xxxx），仅在前面的显式变量都缺失时兜底使用。
SANDBOX_ID_ENV_KEYS: tuple[str, ...] = (
    "TESTAGENT_CLOUD_SERVICE_ID",
    "SANDBOX_ID",
    "TESTAGENT_SANDBOX_ID",
    "AGENT_SANDBOX_ID",
    "SANDBOX_SERVICE_ID",
    "TESTAGENT_SAP_ID",
)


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


def _env_float(*keys: str, default: float) -> float:
    raw = _env_str(*keys)
    if raw is None:
        return default
    try:
        return float(raw)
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


def resolve_sandbox_id() -> str:
    """从环境变量解析沙箱 ID（简版，只取值）。

    允许用 ``SANDBOX_ID_ENV_KEY`` 显式指定要读取的变量名（方便沙箱注入
    ``SANDBOX_INSTANCE_ID`` 之类的自定义 key）。
    """

    return resolve_sandbox_id_with_source()[0]


def resolve_sandbox_id_with_source() -> tuple[str, str]:
    """从环境变量解析沙箱 ID，返回 ``(值, 来源说明)``。

    来源说明形如 ``env:TESTAGENT_CLOUD_SERVICE_ID``；找不到时返回
    ``("", "")``。用于启动日志诊断"沙箱 ID 到底是从哪个变量来的"。
    """

    explicit_key = _env_str("SANDBOX_ID_ENV_KEY")
    if explicit_key:
        value = _env_str(explicit_key)
        if value:
            return value, f"env:{explicit_key} (SANDBOX_ID_ENV_KEY 指定)"
    for key in SANDBOX_ID_ENV_KEYS:
        value = _env_str(key)
        if value:
            return value, f"env:{key}"
    return "", ""


@dataclass(slots=True)
class Settings:
    """运行期配置。"""

    # ---- 服务自身 ----
    service_host: str = "0.0.0.0"
    service_port: int = 8080
    log_level: str = "INFO"

    # ---- 沙箱 ----
    sandbox_id: str = ""

    # ---- 被采集的 agent 服务 ----
    agent_base_url: str = "http://127.0.0.1:4096"
    agent_username: str = "opencode"
    agent_password: str = ""
    # 直接指定 Basic 凭据（base64(user:password)），来自 share 链接里的 auth_token
    agent_auth_token: str = ""
    # 未配置密码/令牌时，向 agent 的 bootstrap 接口换取凭据（见 agent_auth_path）
    agent_auth_bootstrap: bool = True
    agent_auth_path: str = "/testagent/server/auth"
    # bootstrap 失败（旧版核心没有该接口）时，读取本机 testagent 进程环境变量里的
    # OPENCODE_SERVER_PASSWORD 兜底（仅 Windows）
    agent_auth_process_lookup: bool = True
    agent_directory: str | None = None
    agent_timeout_seconds: float = 30.0
    agent_list_limit: int = 200
    agent_concurrency: int = 4
    agent_retries: int = 3

    # ---- 扫描策略 ----
    scan_interval_seconds: int = 3600
    scan_align_to_hour: bool = True
    scan_on_start: bool = True
    # 只扫描"当天"（本地 00:00 起）的会话
    scan_same_day_only: bool = True
    scan_lookback_hours: int = 24
    scan_overlap_seconds: int = 120
    scan_max_sessions: int = 500
    # 空闲期门控：无运行中会话且最近 quiet 秒内无会话更新才扫描
    scan_idle_required: bool = True
    scan_idle_quiet_seconds: int = 300
    scan_idle_retry_seconds: int = 60
    scan_idle_max_wait_seconds: int = 1800

    # ---- 判定阈值 ----
    tool_error_rate_threshold: float = 0.05
    min_tool_calls: int = 1

    # ---- 回调上报 ----
    report_callback_url: str = ""
    report_callback_token: str = ""
    report_callback_timeout_seconds: float = 15.0
    report_callback_retries: int = 3
    report_only_new: bool = True
    report_dry_run: bool = False

    # ---- session-manager（规则来源 + 采集数据入库）----
    manager_enabled: bool = True
    manager_base_url: str = "http://127.0.0.1:8090"
    manager_timeout_seconds: float = 10.0
    manager_retries: int = 3
    manager_ingest_token: str = ""
    # 规则来源：manager=接口读取（失败/为空回退内置）；builtin=仅内置；merged=内置+接口
    rules_source: str = "manager"

    # ---- 状态 ----
    state_file: Path = field(default_factory=lambda: Path("data/state.json"))

    # 内部：正则扫描单个文本字段的最大字符数，避免超长输出拖慢扫描
    text_scan_limit: int = 20_000

    @classmethod
    def from_env(cls, *, dotenv: str | Path | None = ".env") -> "Settings":
        if dotenv is not None:
            applied = load_dotenv(dotenv)
            if applied:
                logging.getLogger(__name__).info("已加载 .env 变量 %s 个: %s", len(applied), sorted(applied)[:10])
        return cls(
            service_host=_env_str("SERVICE_HOST", default="0.0.0.0") or "0.0.0.0",
            service_port=_env_int("SERVICE_PORT", default=8080),
            log_level=(_env_str("LOG_LEVEL", default="INFO") or "INFO").upper(),
            sandbox_id=resolve_sandbox_id(),
            agent_base_url=(
                _env_str("AGENT_BASE_URL", "OPENCODE_BASE_URL", default="http://127.0.0.1:4096")
                or "http://127.0.0.1:4096"
            ),
            agent_username=_env_str("AGENT_USERNAME", "OPENCODE_SERVER_USERNAME", default="opencode") or "opencode",
            agent_password=_env_str("AGENT_PASSWORD", "OPENCODE_SERVER_PASSWORD", default="") or "",
            agent_auth_token=_env_str("AGENT_AUTH_TOKEN", "OPENCODE_SERVER_AUTH_TOKEN", default="") or "",
            agent_auth_bootstrap=_env_bool("AGENT_AUTH_BOOTSTRAP", default=True),
            agent_auth_process_lookup=_env_bool("AGENT_AUTH_PROCESS_LOOKUP", default=True),
            agent_auth_path=_env_str("AGENT_AUTH_PATH", default="/testagent/server/auth")
            or "/testagent/server/auth",
            agent_directory=_env_str("AGENT_DIRECTORY"),
            agent_timeout_seconds=_env_float("AGENT_TIMEOUT_SECONDS", default=30.0),
            agent_list_limit=_env_int("AGENT_LIST_LIMIT", default=200),
            agent_concurrency=max(1, _env_int("AGENT_CONCURRENCY", default=4)),
            agent_retries=max(1, _env_int("AGENT_RETRIES", default=3)),
            scan_interval_seconds=max(60, _env_int("SCAN_INTERVAL_SECONDS", default=3600)),
            scan_align_to_hour=_env_bool("SCAN_ALIGN_TO_HOUR", default=True),
            scan_on_start=_env_bool("SCAN_ON_START", default=True),
            scan_same_day_only=_env_bool("SCAN_SAME_DAY_ONLY", default=True),
            scan_lookback_hours=max(1, _env_int("SCAN_LOOKBACK_HOURS", default=24)),
            scan_overlap_seconds=max(0, _env_int("SCAN_OVERLAP_SECONDS", default=120)),
            scan_max_sessions=max(1, _env_int("SCAN_MAX_SESSIONS", default=500)),
            scan_idle_required=_env_bool("SCAN_IDLE_REQUIRED", default=True),
            scan_idle_quiet_seconds=max(0, _env_int("SCAN_IDLE_QUIET_SECONDS", default=300)),
            scan_idle_retry_seconds=max(5, _env_int("SCAN_IDLE_RETRY_SECONDS", default=60)),
            scan_idle_max_wait_seconds=max(60, _env_int("SCAN_IDLE_MAX_WAIT_SECONDS", default=1800)),
            tool_error_rate_threshold=_env_float("TOOL_ERROR_RATE_THRESHOLD", default=0.05),
            min_tool_calls=max(1, _env_int("MIN_TOOL_CALLS", default=1)),
            report_callback_url=_env_str("REPORT_CALLBACK_URL", default="") or "",
            report_callback_token=_env_str("REPORT_CALLBACK_TOKEN", default="") or "",
            report_callback_timeout_seconds=_env_float("REPORT_CALLBACK_TIMEOUT_SECONDS", default=15.0),
            report_callback_retries=max(1, _env_int("REPORT_CALLBACK_RETRIES", default=3)),
            report_only_new=_env_bool("REPORT_ONLY_NEW", default=True),
            report_dry_run=_env_bool("REPORT_DRY_RUN", default=False),
            manager_enabled=_env_bool("MANAGER_ENABLED", default=True),
            manager_base_url=_env_str("MANAGER_BASE_URL", default="http://127.0.0.1:8090")
            or "http://127.0.0.1:8090",
            manager_timeout_seconds=_env_float("MANAGER_TIMEOUT_SECONDS", default=10.0),
            manager_retries=max(1, _env_int("MANAGER_RETRIES", default=3)),
            manager_ingest_token=_env_str("MANAGER_INGEST_TOKEN", default="") or "",
            rules_source=(_env_str("RULES_SOURCE", default="manager") or "manager").lower(),
            state_file=Path(_env_str("STATE_FILE", default="data/state.json") or "data/state.json"),
        )
        if settings.rules_source not in ("manager", "builtin", "merged"):
            settings.rules_source = "manager"
        return settings

    @property
    def agent_auth_mode(self) -> str:
        """agent 鉴权来源：password / token / bootstrap / none。"""

        if self.agent_password:
            return "password"
        if self.agent_auth_token:
            return "token"
        if self.agent_auth_bootstrap:
            return "bootstrap"
        return "none"

    def masked(self) -> dict[str, object]:
        """用于日志输出的配置快照（隐去密码/令牌）。"""

        data = {
            "service": {"host": self.service_host, "port": self.service_port, "logLevel": self.log_level},
            "sandboxId": self.sandbox_id or "<unset>",
            "agent": {
                "baseUrl": self.agent_base_url,
                "username": self.agent_username,
                "passwordSet": bool(self.agent_password),
                "authMode": self.agent_auth_mode,
                "authTokenSet": bool(self.agent_auth_token),
                "authPath": self.agent_auth_path,
                "processLookup": self.agent_auth_process_lookup,
                "directory": self.agent_directory,
                "listLimit": self.agent_list_limit,
                "concurrency": self.agent_concurrency,
            },
            "scan": {
                "intervalSeconds": self.scan_interval_seconds,
                "alignToHour": self.scan_align_to_hour,
                "onStart": self.scan_on_start,
                "sameDayOnly": self.scan_same_day_only,
                "lookbackHours": self.scan_lookback_hours,
                "maxSessions": self.scan_max_sessions,
                "idleRequired": self.scan_idle_required,
                "idleQuietSeconds": self.scan_idle_quiet_seconds,
                "idleRetrySeconds": self.scan_idle_retry_seconds,
                "idleMaxWaitSeconds": self.scan_idle_max_wait_seconds,
            },
            "rules": {
                "toolErrorRateThreshold": self.tool_error_rate_threshold,
                "minToolCalls": self.min_tool_calls,
            },
            "report": {
                "callbackUrl": self.report_callback_url or "<dry-run>",
                "tokenSet": bool(self.report_callback_token),
                "onlyNew": self.report_only_new,
                "dryRun": self.report_dry_run,
            },
            "manager": {
                "enabled": self.manager_enabled,
                "baseUrl": self.manager_base_url,
                "ingestTokenSet": bool(self.manager_ingest_token),
                "rulesSource": self.rules_source,
            },
        }
        return data

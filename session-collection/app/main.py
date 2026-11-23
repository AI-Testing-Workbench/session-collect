"""服务入口。

    python -m app.main           # 直接启动
    uvicorn app.main:app         # 或者交给 uvicorn
"""

from __future__ import annotations

import logging

from .api import create_app
from .config import SANDBOX_ID_ENV_KEYS, Settings, resolve_sandbox_id_with_source

settings = Settings.from_env()

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)

app = create_app(settings)

_startup_logger = logging.getLogger("app.main")

# 沙箱 ID 未配置时，尝试从 agent 进程环境变量兜底读取（Windows；读不到则保持为空）
if not settings.sandbox_id and settings.agent_auth_process_lookup:
    try:
        from .process_auth import find_sandbox_id

        detected = find_sandbox_id(settings.agent_base_url, SANDBOX_ID_ENV_KEYS)
        if detected:
            settings.sandbox_id = detected
            _startup_logger.warning(
                "沙箱 ID 未在采集服务自身环境中找到，已从 agent 进程环境变量兜底解析: %s。"
                "通常原因是 TESTAGENT_CLOUD_SERVICE_ID 没有对启动采集服务的终端生效——"
                "$env:X=\"y\" 只对当前 PowerShell 会话有效（另开终端/IDE 启动就读不到）；"
                "setx 设置后已打开的终端不会刷新，需重开终端；"
                "也可写入本项目 .env 文件（KEY=VALUE）长期生效",
                detected,
            )
    except Exception as exc:  # noqa: BLE001 - 探测失败不影响启动
        _startup_logger.debug("从 agent 进程探测沙箱 ID 失败: %s", exc)

if settings.sandbox_id:
    _, sandbox_source = resolve_sandbox_id_with_source()
    _startup_logger.info(
        "沙箱 ID=%s（来源: %s）",
        settings.sandbox_id,
        sandbox_source or f"agent 进程兜底探测（采集服务自身环境变量 {SANDBOX_ID_ENV_KEYS[:5]} 均未找到）",
    )
else:
    _startup_logger.error(
        "环境变量 TESTAGENT_CLOUD_SERVICE_ID 未设置且未能从 agent 进程自动探测："
        "session-manager 的采集数据写入接口会因 sandboxId 为空返回 400。"
        "PowerShell 请用 $env:TESTAGENT_CLOUD_SERVICE_ID=\"xxx\"（每个变量一条，分号或换行分隔），"
        "或改用项目根目录 .env 文件配置"
    )
if not settings.report_callback_url:
    _startup_logger.warning(
        "环境变量 REPORT_CALLBACK_URL 未设置：匹配结果只记日志、不会回调。"
        "PowerShell 请用 $env:REPORT_CALLBACK_URL=\"http://...\"，或改用 .env 文件配置"
    )


def run() -> None:
    import uvicorn

    uvicorn.run(
        app,
        host=settings.service_host,
        port=settings.service_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()

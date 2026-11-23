"""session-manager 服务入口。

    python -m app.main                       # 直接启动（默认 TDSQL）
    python -m app.main --db-type mysql       # 本地测试：改用 MySQL 8.0
    python -m app.main --db-type sqlite      # 无外部数据库时：本地 SQLite 文件库
    python -m app.main --db-type mysql --port 8091
    uvicorn app.main:app                     # 或者交给 uvicorn（用 .env 配置）

后端类型也可以用环境变量 ``DB_TYPE=tdsql|mysql|sqlite`` 指定；命令行参数优先于
环境变量。各后端的连接参数相互独立（``TDSQL_*`` / ``MYSQL_*`` / ``SQLITE_PATH``）。
"""

from __future__ import annotations

import argparse
import logging
import os

from .api import create_app
from .config import Settings


def _apply_cli_overrides() -> None:
    """把命令行参数灌进 os.environ（仅覆盖显式给出的项，优先于 .env）。"""

    parser = argparse.ArgumentParser(prog="session-manager", description="session 采集规则管理与采集数据存储服务")
    parser.add_argument(
        "--db-type",
        choices=("tdsql", "mysql", "sqlite"),
        default=None,
        help="数据库后端：tdsql（默认，生产）/ mysql（MySQL 8.0 本地测试）/ sqlite（零依赖本地文件库）",
    )
    parser.add_argument("--host", default=None, help="服务监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="服务端口（默认 8090）")
    args, _ = parser.parse_known_args()

    if args.db_type:
        os.environ["DB_TYPE"] = args.db_type
    if args.host:
        os.environ["SERVICE_HOST"] = args.host
    if args.port:
        os.environ["SERVICE_PORT"] = str(args.port)


_apply_cli_overrides()
settings = Settings.from_env()

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)

app = create_app(settings)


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

"""HTTP 接口层（FastAPI）。

对外提供：

* ``GET  /health``                        存活/调度状态
* ``GET  /api/v1/sessions/completed``     查询 agent 中"已完成"的 session（可按需深度分析）
* ``POST /api/v1/scan``                   立即触发一轮扫描（默认不真发回调，需显式 dryRun=false）
* ``GET  /api/v1/scans``                  最近的扫描记录
* ``GET  /api/v1/scans/latest``           最近一次扫描的完整结果
* ``GET  /api/v1/idle``                   agent 空闲期判定（无运行中会话 + 静默阈值）
* ``GET  /api/v1/state``                  去重状态概览
* ``GET  /api/v1/config``                 生效配置（隐去敏感项）
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from . import __version__
from .agent_client import AgentApiError
from .analyzer import analyze_session
from .config import Settings
from .loopguard import install_connection_reset_filter
from .patterns import ABNORMAL_RULES, SUCCESS_RULES
from .scanner import ScanInProgressError, Scanner
from .scheduler import ScanScheduler

logger = logging.getLogger(__name__)


class ScanRequest(BaseModel):
    """``POST /api/v1/scan`` 的请求体。"""

    sinceHours: float | None = Field(default=None, ge=0, le=24 * 30, description="覆盖最近多少小时；不传则用状态水位线（只扫当天时会钳到 00:00）")
    dryRun: bool | None = Field(default=None, description="是否只组装 payload 不真发回调；不传则用配置")
    includeSessions: bool = Field(default=True, description="响应中是否带每个 session 的明细")
    waitForIdle: bool = Field(
        default=False,
        description="是否等待 agent 空闲期再扫描（最多等 SCAN_IDLE_MAX_WAIT_SECONDS，超时返回 409）",
    )


def create_app(
    settings: Settings | None = None,
    *,
    scanner: Scanner | None = None,
    scheduler: ScanScheduler | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Windows: 吞掉 Proactor 连接销毁阶段的 ConnectionResetError 噪声（不影响请求）
        install_connection_reset_filter(asyncio.get_running_loop())
        active_scanner = scanner or Scanner(settings)
        active_scheduler = scheduler or ScanScheduler(settings, active_scanner)
        app.state.settings = settings
        app.state.scanner = active_scanner
        app.state.scheduler = active_scheduler

        await active_scanner.start()
        if start_scheduler:
            active_scheduler.start()
        logger.info("session-collection 启动完成: %s", settings.masked())
        try:
            yield
        finally:
            await active_scheduler.stop()
            await active_scanner.stop()
            logger.info("session-collection 已停止")

    app = FastAPI(
        title="session-collection",
        version=__version__,
        description="扫描 testagent 已完成 session，按规则识别异常/正常完成/工具错误率并回调上报",
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------ #
    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, Any]:
        return {"service": "session-collection", "version": __version__, "docs": "/docs", "health": "/health"}

    @app.get("/health", summary="健康检查")
    async def health(probe: bool = Query(default=False, description="是否顺带探测 agent 连通性")) -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        state_scheduler: ScanScheduler = app.state.scheduler
        last = state_scanner.last_result
        body: dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "sandboxId": settings.sandbox_id,
            "agent": {"baseUrl": settings.agent_base_url, "directory": settings.agent_directory},
            "scheduler": state_scheduler.info(),
            "scanning": state_scanner.is_scanning,
            "state": state_scanner.state.snapshot(),
            "lastScan": last.to_dict(include_sessions=False) if last else None,
            "time": int(time.time() * 1000),
        }
        if probe:
            ok = await state_scanner.client.probe()
            body["agent"]["reachable"] = ok
            if not ok:
                body["status"] = "degraded"
        return body

    # ------------------------------------------------------------------ #
    @app.get("/api/v1/sessions/completed", summary="查询已完成的 session")
    async def list_completed_sessions(
        sinceHours: float = Query(default=24, ge=0, le=24 * 30, description="只查最近 N 小时更新过的会话"),
        limit: int = Query(default=100, ge=1, le=1000),
        analyze: bool = Query(default=False, description="是否拉取消息做深度判定（较慢）"),
    ) -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        since_ms = int(time.time() * 1000) - int(sinceHours * 3600 * 1000) if sinceHours else None
        try:
            sessions, skipped = await state_scanner.client.list_completed_sessions(since_ms=since_ms, limit=limit)
        except AgentApiError as exc:
            raise HTTPException(status_code=502, detail=f"查询 agent 失败: {exc}") from exc

        items: list[dict[str, Any]] = []
        if not analyze:
            for info in sessions:
                items.append(_light_session(info, settings.sandbox_id))
            return {
                "sandboxId": settings.sandbox_id,
                "analyzed": False,
                "count": len(items),
                "skippedBusy": skipped,
                "sessions": items,
            }

        semaphore = asyncio.Semaphore(settings.agent_concurrency)

        async def run(info: dict[str, Any]) -> dict[str, Any] | None:
            session_id = str(info.get("id") or "")
            async with semaphore:
                try:
                    archive = await state_scanner.client.export_session(session_id)
                except AgentApiError as exc:
                    logger.warning("查询会话 %s 明细失败: %s", session_id, exc)
                    return None
            analysis = analyze_session(
                archive,
                sandbox_id=settings.sandbox_id,
                tool_error_rate_threshold=settings.tool_error_rate_threshold,
                min_tool_calls=settings.min_tool_calls,
                text_scan_limit=settings.text_scan_limit,
            )
            return analysis.to_dict()

        results = [item for item in await asyncio.gather(*(run(info) for info in sessions)) if item]
        completed = [item for item in results if item["status"] == "completed"]
        return {
            "sandboxId": settings.sandbox_id,
            "analyzed": True,
            "count": len(completed),
            "skippedBusy": skipped,
            "sessions": completed,
        }

    # ------------------------------------------------------------------ #
    @app.post("/api/v1/scan", summary="立即执行一轮扫描")
    async def trigger_scan(request: ScanRequest | None = None) -> dict[str, Any]:
        body = request or ScanRequest()
        state_scanner: Scanner = app.state.scanner
        since_ms = None
        if body.sinceHours is not None:
            since_ms = int(time.time() * 1000) - int(body.sinceHours * 3600 * 1000)
        if body.waitForIdle:
            idle = await state_scanner.wait_for_idle()
            if not idle.idle:
                raise HTTPException(status_code=409, detail=f"agent 未进入空闲期，未执行扫描: {idle.reason}")
        try:
            result = await state_scanner.scan(
                trigger="manual",
                since_ms=since_ms,
                dry_run=body.dryRun,
            )
        except ScanInProgressError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return result.to_dict(include_sessions=body.includeSessions)

    @app.get("/api/v1/scans", summary="最近的扫描记录")
    async def list_scans(limit: int = Query(default=10, ge=1, le=50)) -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        return {
            "count": len(state_scanner.history()),
            "scans": [item.to_dict(include_sessions=False) for item in state_scanner.history()[:limit]],
        }

    @app.get("/api/v1/scans/latest", summary="最近一次扫描结果")
    async def latest_scan() -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        last = state_scanner.last_result
        if last is None:
            return {"found": False}
        return {"found": True, "scan": last.to_dict(include_sessions=True)}

    @app.get("/api/v1/idle", summary="agent 空闲期判定")
    async def idle_state() -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        current = await state_scanner.check_idle()
        return {"idle": current.to_dict(), "deferrals": state_scanner.idle_deferrals}

    @app.get("/api/v1/state", summary="去重状态概览")
    async def state_overview() -> dict[str, Any]:
        state_scanner: Scanner = app.state.scanner
        return state_scanner.state.snapshot()

    @app.get("/api/v1/config", summary="生效配置（隐去敏感项）")
    async def effective_config() -> dict[str, Any]:
        data = settings.masked()
        data["rules"]["abnormalPatterns"] = len(ABNORMAL_RULES)
        data["rules"]["successPatterns"] = len(SUCCESS_RULES)
        return data

    return app


def _light_session(info: dict[str, Any], sandbox_id: str) -> dict[str, Any]:
    time_info = info.get("time") if isinstance(info.get("time"), dict) else {}
    return {
        "sessionId": info.get("id"),
        "sandboxId": sandbox_id,
        "title": info.get("title"),
        "parentId": info.get("parentID"),
        "directory": info.get("directory"),
        "agent": info.get("agent"),
        "createdAt": (time_info or {}).get("created"),
        "updatedAt": (time_info or {}).get("updated"),
    }

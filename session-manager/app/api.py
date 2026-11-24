"""FastAPI 路由：规则三接口 + 采集数据写入/按时间段查询 + 前端页面。

接口清单：

* ``GET  /``                      前端规则配置页面
* ``GET  /health``                健康检查（含 TDSQL 状态）
* ``POST /api/v1/rules``          添加采集规则
* ``GET  /api/v1/rules``          读取采集规则（``enabledOnly=true`` 只取启用中的）
* ``PUT  /api/v1/rules/{id}``     编辑采集规则（部分更新，含启用/停用）
* ``DELETE /api/v1/rules/{id}``   删除采集规则（也支持按 name：``?name=xxx``）
* ``POST /api/v1/collections``    采集服务写入采集数据（单条或批量）
* ``GET  /api/v1/collections``    按时间段查询采集数据（``startTime``/``endTime`` 毫秒）
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse

from . import __version__
from .config import Settings
from .db import Database, DatabaseError
from .models import CollectionIngest, RuleCreate, RuleUpdate, validate_pattern

logger = logging.getLogger(__name__)

_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")

_MILLIS_PER_DAY = 24 * 3600 * 1000


def _parse_time_param(raw: str | None, *, end_of_day: bool = False) -> datetime | None:
    """时间参数：支持毫秒时间戳与 ``YYYY-MM-DD[ HH:MM:SS]`` 两种写法。"""

    if raw is None or raw.strip() == "":
        return None
    raw = raw.strip()
    if raw.replace(".", "", 1).isdigit():
        ms = int(float(raw))
        return datetime.fromtimestamp(ms / 1000)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d" and end_of_day:
            # 结束时间只给日期时，取当天 23:59:59.999
            return datetime.fromtimestamp(
                (int(dt.timestamp() * 1000) + _MILLIS_PER_DAY - 1) / 1000
            )
        return dt
    raise HTTPException(status_code=400, detail=f"无法解析时间参数: {raw}（支持毫秒时间戳或 YYYY-MM-DD HH:MM:SS）")


def create_app(settings: Settings, database: Database | None = None) -> FastAPI:
    db = database or Database(settings)
    app = FastAPI(
        title="session-manager",
        version=__version__,
        description="session 采集规则管理 + 采集数据存储（TDSQL evaluation_collect）",
    )
    app.state.settings = settings
    app.state.db = db

    # ---------------------------------------------------------------- #
    async def _run_db(fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _check_ingest_token(token: str | None) -> None:
        expected = settings.ingest_token
        if expected and token != f"Bearer {expected}":
            raise HTTPException(status_code=401, detail="ingest token 校验失败")

    # ---------------------------------------------------------------- #
    @app.get("/", summary="前端规则配置页面", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(os.path.join(_STATIC_DIR, "index.html"))

    @app.on_event("startup")
    async def _startup() -> None:
        ok = await _run_db(db.initialize)
        if not ok:
            logger.warning("数据库未就绪，规则/采集接口将返回 503：请检查 DB_TYPE 及对应 TDSQL_*/MYSQL_* 配置")

    # ---------------------------------------------------------------- #
    @app.get("/health", summary="健康检查")
    async def health() -> dict[str, Any]:
        available = await _run_db(db.available)
        return {
            "status": "ok" if available else "degraded",
            "version": __version__,
            "config": settings.masked(),
            "db": {"available": available, "lastError": db.last_error},
        }

    # ----------------------------- 规则 ------------------------------ #
    @app.post("/api/v1/rules", summary="添加采集规则", status_code=201)
    async def create_rule(body: RuleCreate) -> dict[str, Any]:
        try:
            rule = await _run_db(
                db.insert_rule,
                name=body.name.strip(),
                category=body.category,
                pattern=body.pattern,
                severity=body.severity,
                description=(body.description or "").strip() or None,
                enabled=body.enabled,
            )
        except DatabaseError as exc:
            status = 409 if "已存在" in str(exc) else 503
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return {"rule": rule}

    @app.get("/api/v1/rules", summary="读取采集规则列表")
    async def list_rules(
        enabledOnly: bool = Query(default=False, alias="enabledOnly", description="只返回启用的规则"),
    ) -> dict[str, Any]:
        try:
            rules = await _run_db(db.list_rules, enabled_only=enabledOnly)
        except DatabaseError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"count": len(rules), "rules": rules}

    @app.put("/api/v1/rules/{rule_id}", summary="编辑采集规则（部分更新，含启用/停用）")
    async def update_rule(rule_id: int, body: RuleUpdate) -> dict[str, Any]:
        # 类别与 pattern 可能分别修改，用"生效值"做交叉校验：
        # 改了 pattern 用新 pattern 校验；类别改了/没改都要和新旧组合匹配
        effective_category = body.category
        effective_pattern = body.pattern
        if effective_pattern is not None or effective_category is not None:
            try:
                existing = await _run_db(db.get_rule, rule_id=rule_id)
            except DatabaseError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if existing is None:
                raise HTTPException(status_code=404, detail=f"规则不存在: id={rule_id}")
            effective_category = effective_category or existing["category"]
            effective_pattern = effective_pattern if effective_pattern is not None else existing["pattern"]
            try:
                normalized = validate_pattern(effective_category, effective_pattern)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            body.pattern = normalized

        try:
            rule = await _run_db(
                db.update_rule,
                rule_id,
                name=(body.name.strip() if body.name is not None else None),
                category=body.category,
                pattern=body.pattern,
                severity=body.severity,
                description=body.description,
                enabled=body.enabled,
            )
        except DatabaseError as exc:
            status = 409 if "已存在" in str(exc) else 503
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        if rule is None:
            raise HTTPException(status_code=404, detail=f"规则不存在: id={rule_id}")
        return {"rule": rule}

    @app.delete("/api/v1/rules/{rule_id}", summary="删除采集规则（按 id）")
    async def delete_rule(rule_id: int) -> dict[str, Any]:
        try:
            deleted = await _run_db(db.delete_rule, rule_id)
        except DatabaseError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail=f"规则不存在: id={rule_id}")
        return {"deleted": rule_id}

    @app.delete("/api/v1/rules", summary="删除采集规则（按 name）")
    async def delete_rule_by_name(name: str = Query(min_length=1)) -> dict[str, Any]:
        try:
            rule = await _run_db(db.get_rule, name=name)
            if rule is None:
                raise HTTPException(status_code=404, detail=f"规则不存在: name={name}")
            deleted = await _run_db(db.delete_rule, rule["id"])
        except HTTPException:
            raise
        except DatabaseError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"deleted": rule["id"], "name": name}

    # --------------------------- 采集数据 ---------------------------- #
    @app.post("/api/v1/collections", summary="采集数据写入（供 session-collection 调用）")
    async def ingest_collections(
        body: CollectionIngest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_ingest_token(authorization)

        collected_at = datetime.fromtimestamp(body.collectedAt / 1000) if body.collectedAt else datetime.now()

        rows: list[dict[str, Any]] = []
        for item in body.sessions:
            sandbox_id = (item.sandboxId or body.sandboxId or "").strip()
            if not sandbox_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"session {item.sessionId} 缺少 sandboxId（请求体和 session 内都未提供）",
                )
            rows.append(
                {
                    "scan_id": body.scanId,
                    "sandbox_id": sandbox_id,
                    "session_id": item.sessionId,
                    "title": item.title,
                    "state": item.state,
                    "match_types": ",".join(item.matchTypes),
                    "tool_calls": item.toolCalls,
                    "tool_errors": item.toolErrors,
                    "tool_error_rate": item.toolErrorRate,
                    "error_count": item.errorCount,
                    "retry_count": item.retryCount,
                    "metric_hits": json.dumps(item.metricHits, ensure_ascii=False) if item.metricHits else None,
                    "state_hits": json.dumps(item.stateHits, ensure_ascii=False) if item.stateHits else None,
                    "collected_at": collected_at,
                }
            )

        try:
            affected = await _run_db(db.upsert_collections, rows)
        except DatabaseError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        logger.info("采集数据入库: scan=%s sessions=%s affected=%s", body.scanId, len(rows), affected)
        return {"accepted": len(rows), "affected": affected}

    @app.get("/api/v1/collections", summary="按时间段查询采集数据")
    async def query_collections(
        startTime: str | None = Query(default=None, description="起始时间：毫秒时间戳或 YYYY-MM-DD[ HH:MM:SS]（含）"),
        endTime: str | None = Query(default=None, description="结束时间：毫秒时间戳或 YYYY-MM-DD[ HH:MM:SS]（不含）"),
        sandboxId: str | None = Query(default=None),
        state: str | None = Query(default=None),
        sessionId: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        start = _parse_time_param(startTime)
        end = _parse_time_param(endTime, end_of_day=True)
        if start is None and end is None:
            # 不传时间则默认最近 24 小时，避免全表拉爆
            end = datetime.fromtimestamp(time.time())
            start = datetime.fromtimestamp(time.time() - 24 * 3600)
        try:
            rows = await _run_db(
                db.query_collections,
                start=start,
                end=end,
                sandbox_id=sandboxId,
                state=state,
                session_id=sessionId,
                limit=limit,
                offset=offset,
            )
        except DatabaseError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "count": len(rows),
            "startTime": int(start.timestamp() * 1000) if start else None,
            "endTime": int(end.timestamp() * 1000) if end else None,
            "limit": limit,
            "offset": offset,
            "collections": rows,
        }

    return app

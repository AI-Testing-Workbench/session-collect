"""扫描编排：拉取会话 → 分析 → 去重 → 回调上报。

一次扫描的完整流程：

1. 用状态水位线（上次成功扫描完成时间 − 重叠窗口，首次为 ``lookback`` 小时）算出
   ``window_start``；开启 ``scan_same_day_only`` 时下界再钳到**当天本地 00:00**；
2. ``GET /session?start=window_start`` 拉取该时间窗内更新过的会话；
3. ``GET /session/status`` 过滤掉仍在 busy/retry 的会话（未完成）；
4. 并发 ``GET /session/{id}/export`` 拉取消息并分析；
5. 按三个条件筛出命中项，按状态签名去重；
6. 组装 ``{sandboxId, sessionIds, sessions...}`` 并 POST 到回调地址；
7. 上报成功后写入水位线与已上报记录（失败则保留窗口，下一轮重试）。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from .agent_client import AgentApiError, AgentClient
from .analyzer import analyze_session
from .config import SANDBOX_ID_ENV_KEYS, Settings
from .manager_client import ManagerApiError, ManagerClient
from .models import ScanResult, SendResult, SessionAnalysis
from .patterns import ABNORMAL_RULES, SUCCESS_RULES, PatternRule
from .process_auth import find_sandbox_id
from .reporter import CallbackReporter, build_payload
from .state import StateStore
from .timeutil import local_day_start_ms

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 20


class ScanInProgressError(RuntimeError):
    """上一轮扫描尚未结束。"""


@dataclass(slots=True)
class IdleState:
    """agent 的空闲判定结果。"""

    idle: bool
    reason: str
    checked_at: int
    active_sessions: int = 0
    last_activity_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "idle": self.idle,
            "reason": self.reason,
            "checkedAt": self.checked_at,
            "activeSessions": self.active_sessions,
            "lastActivityAt": self.last_activity_ms,
        }


class Scanner:
    def __init__(
        self,
        settings: Settings,
        *,
        client: AgentClient | None = None,
        state: StateStore | None = None,
        reporter: CallbackReporter | None = None,
        manager: ManagerClient | None = None,
    ) -> None:
        self._settings = settings
        self._client = client or AgentClient(settings)
        self._state = state or StateStore(settings.state_file)
        self._reporter = reporter or CallbackReporter(settings)
        self._manager = manager if manager is not None else ManagerClient(settings)
        self._scan_lock = asyncio.Lock()
        self._history: deque[ScanResult] = deque(maxlen=HISTORY_LIMIT)
        self._last_result: ScanResult | None = None
        self._last_idle: IdleState | None = None
        self._idle_deferrals = 0

    # ------------------------------------------------------------------ #
    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def state(self) -> StateStore:
        return self._state

    @property
    def client(self) -> AgentClient:
        return self._client

    @property
    def last_result(self) -> ScanResult | None:
        return self._last_result

    @property
    def is_scanning(self) -> bool:
        return self._scan_lock.locked()

    def history(self) -> list[ScanResult]:
        return list(reversed(self._history))

    @property
    def last_idle(self) -> IdleState | None:
        return self._last_idle

    @property
    def idle_deferrals(self) -> int:
        return self._idle_deferrals

    async def start(self) -> None:
        await self._state.load()
        removed = self._state.prune()
        if removed:
            logger.info("清理过期上报记录 %s 条", removed)
            await self._state.save()
        await self._ensure_sandbox_id()

    async def _ensure_sandbox_id(self) -> None:
        """沙箱 ID 缺失时，从 agent 进程环境变量兜底探测（Windows）。

        平台启动 testagent 时会把 ``TESTAGENT_CLOUD_SERVICE_ID`` 等变量注入其子进程
        环境；采集服务自身没配时复用同一份值，避免写库接口因 sandboxId 为空 400。
        探测只在内存里做一次，失败不阻断启动。
        """

        if self._settings.sandbox_id or not self._settings.agent_auth_process_lookup:
            return
        try:
            found = await asyncio.to_thread(
                find_sandbox_id, self._settings.agent_base_url, SANDBOX_ID_ENV_KEYS
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("从 agent 进程探测沙箱 ID 失败: %s", exc)
            return
        if found:
            self._settings.sandbox_id = found
            logger.warning(
                "沙箱 ID 未在采集服务自身环境中找到，已从 agent 进程环境变量兜底解析: %s"
                "（检查 TESTAGENT_CLOUD_SERVICE_ID 是否对启动采集服务的终端生效："
                "$env:X=\"y\" 仅当前会话有效；setx 需重开终端；或写入项目 .env 文件）",
                found,
            )

    async def stop(self) -> None:
        await self._client.close()
        await self._reporter.aclose()
        await self._manager.close()
        try:
            await self._state.save()
        except OSError as exc:  # 退出阶段不再抛出
            logger.warning("退出时保存状态失败: %s", exc)

    # ------------------------------------------------------------------ #
    # 空闲期判定
    # ------------------------------------------------------------------ #
    async def check_idle(self, *, now_ms: int | None = None) -> IdleState:
        """判断 agent 当前是否处于"没有任何 session 活动"的空闲期。

        判定顺序（任一不满足即视为活动期）：

        1. ``GET /session/status`` 里没有 ``busy`` / ``retry`` 的会话；
        2. 最近一个有更新的会话，其 ``time.updated`` 距现在超过
           ``scan_idle_quiet_seconds``（默认 5 分钟）。

        状态接口不可用时按"活动期"处理（保守：宁可晚扫，也不在跑任务时扫）。
        """

        settings = self._settings
        now = now_ms or int(time.time() * 1000)
        if not settings.scan_idle_required:
            state = IdleState(idle=True, reason="空闲门控已关闭", checked_at=now)
            self._last_idle = state
            return state

        status_map, status_known = await self._client.session_status()
        if not status_known:
            state = IdleState(idle=False, reason="无法获取 session 状态，按活动期处理", checked_at=now)
            self._last_idle = state
            return state

        active = [
            session_id
            for session_id, status in status_map.items()
            if isinstance(status, dict) and status.get("type") in ("busy", "retry")
        ]
        if active:
            state = IdleState(
                idle=False,
                reason=f"{len(active)} 个会话正在运行（busy/retry）",
                checked_at=now,
                active_sessions=len(active),
            )
            self._last_idle = state
            return state

        try:
            latest = await self._client.list_sessions(limit=1)
        except AgentApiError as exc:
            state = IdleState(idle=False, reason=f"无法获取最近会话，按活动期处理: {exc}", checked_at=now)
            self._last_idle = state
            return state

        last_updated: int | None = None
        if latest:
            time_info = latest[0].get("time")
            if isinstance(time_info, dict):
                raw = time_info.get("updated")
                if isinstance(raw, (int, float)) and raw > 0:
                    last_updated = int(raw)

        quiet_ms = settings.scan_idle_quiet_seconds * 1000
        if last_updated is not None and now - last_updated < quiet_ms:
            idle_seconds = max(0, int((now - last_updated) / 1000))
            state = IdleState(
                idle=False,
                reason=f"最近 {idle_seconds}s 内仍有会话活动（静默阈值 {settings.scan_idle_quiet_seconds}s）",
                checked_at=now,
                last_activity_ms=last_updated,
            )
            self._last_idle = state
            return state

        state = IdleState(
            idle=True,
            reason=(
                "空闲：无运行中会话"
                + (f"，最近一次活动在 {max(0, int((now - last_updated) / 1000))}s 前" if last_updated else "，且无历史会话")
            ),
            checked_at=now,
            last_activity_ms=last_updated,
        )
        self._last_idle = state
        return state

    async def wait_for_idle(
        self,
        *,
        max_wait_seconds: int | None = None,
        retry_seconds: int | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> IdleState:
        """轮询等待空闲期，返回最后一次判定结果。

        超过 ``max_wait_seconds`` 仍未空闲时返回非 idle 结果（调用方据此跳过本轮），
        不会无限等待；``stop_event`` 被置位时立即返回。
        """

        settings = self._settings
        if not settings.scan_idle_required:
            return await self.check_idle()

        max_wait = settings.scan_idle_max_wait_seconds if max_wait_seconds is None else max_wait_seconds
        retry = settings.scan_idle_retry_seconds if retry_seconds is None else retry_seconds
        deadline = time.time() + max_wait

        while True:
            state = await self.check_idle()
            if state.idle:
                return state
            if stop_event is not None and stop_event.is_set():
                return state
            remaining = deadline - time.time()
            if remaining <= 0:
                logger.warning("等待空闲期超时（%ss），本轮不扫描（最后状态：%s）", max_wait, state.reason)
                return state

            self._idle_deferrals += 1
            wait_seconds = max(1, min(retry, int(remaining)))
            logger.info(
                "agent 非空闲（%s），%ss 后重试；最多再等 %ss",
                state.reason,
                wait_seconds,
                int(remaining),
            )
            if not await self._sleep_or_stop(wait_seconds, stop_event):
                return state

    @staticmethod
    async def _sleep_or_stop(seconds: float, stop_event: asyncio.Event | None) -> bool:
        """睡眠指定秒数；``stop_event`` 提前置位时返回 False。"""

        if stop_event is None:
            await asyncio.sleep(seconds)
            return True
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            return True
        return False

    # ------------------------------------------------------------------ #
    def _resolve_window_start(self, since_ms: int | None) -> int:
        """计算本轮扫描的时间下界，开启"只扫当天"时钳到当天本地 00:00。"""

        settings = self._settings
        now_ms = int(time.time() * 1000)
        day_start = local_day_start_ms(now_ms) if settings.scan_same_day_only else None

        if since_ms is not None:
            window = int(since_ms)
            if day_start is not None and window < day_start:
                logger.info("指定的起始时间早于当天 00:00，窗口收敛到当天起点")
                window = day_start
            return window

        return self._state.watermark_ms(
            lookback_hours=settings.scan_lookback_hours,
            overlap_seconds=settings.scan_overlap_seconds,
            day_start_ms=day_start,
        )

    # ------------------------------------------------------------------ #
    async def scan(
        self,
        *,
        trigger: str = "schedule",
        since_ms: int | None = None,
        dry_run: bool | None = None,
    ) -> ScanResult:
        if self._scan_lock.locked():
            raise ScanInProgressError("上一轮扫描尚未结束")

        async with self._scan_lock:
            result = await self._scan(trigger=trigger, since_ms=since_ms, dry_run=dry_run)
            self._last_result = result
            self._history.append(result)
            logger.info(
                "扫描完成 scan_id=%s trigger=%s listed=%s analyzed=%s matched=%s reported=%s 耗时=%sms",
                result.scan_id,
                result.trigger,
                result.sessions_listed,
                result.sessions_analyzed,
                len(result.matched),
                len(result.reported),
                result.duration_ms,
            )
            return result

    # ------------------------------------------------------------------ #
    async def _scan(self, *, trigger: str, since_ms: int | None, dry_run: bool | None) -> ScanResult:
        settings = self._settings
        started_at = int(time.time() * 1000)
        scan_id = f"{time.strftime('%Y%m%dT%H%M%S', time.localtime())}-{uuid.uuid4().hex[:6]}"
        window_start = self._resolve_window_start(since_ms)

        result = ScanResult(
            scan_id=scan_id,
            trigger=trigger,
            started_at=started_at,
            window_start=window_start,
            window_end=started_at,
        )

        # 0) 采集规则：session-manager 接口读取（失败/为空回退内置）
        abnormal_rules, success_rules, rate_threshold, rules_source, rules_count = await self._load_rules()
        result.rules_source = rules_source
        result.rules_count = rules_count

        # 1) 拉会话列表
        try:
            sessions = await self._client.list_sessions(since_ms=window_start, limit=settings.agent_list_limit)
        except AgentApiError as exc:
            result.error = f"拉取会话列表失败: {exc}"
            result.finished_at = int(time.time() * 1000)
            logger.error(result.error)
            return result

        if len(sessions) >= settings.agent_list_limit:
            logger.warning(
                "会话列表达到 limit=%s 上限，可能存在未被扫描的会话（可调大 AGENT_LIST_LIMIT）",
                settings.agent_list_limit,
            )
        if len(sessions) > settings.scan_max_sessions:
            logger.warning(
                "会话数 %s 超过 SCAN_MAX_SESSIONS=%s，仅扫描最新的部分",
                len(sessions),
                settings.scan_max_sessions,
            )
            sessions = sessions[: settings.scan_max_sessions]
        result.sessions_listed = len(sessions)

        # 2) 过滤仍在运行的会话
        status_map, status_known = await self._client.session_status()
        candidates: list[dict[str, Any]] = []
        for item in sessions:
            session_id = str(item.get("id") or "")
            if not session_id:
                continue
            status = status_map.get(session_id) or {}
            if status.get("type") in ("busy", "retry"):
                result.sessions_skipped_busy += 1
                continue
            candidates.append(item)

        # 3) 并发拉取 + 分析
        analyses = await self._analyze_all(
            candidates,
            result=result,
            abnormal_rules=abnormal_rules,
            success_rules=success_rules,
            tool_error_rate_threshold=rate_threshold,
        )

        # 4) 过滤 & 去重
        matched: list[SessionAnalysis] = []
        for analysis in analyses:
            if not analysis.matched:
                continue
            if not status_known and analysis.status == "unfinished":
                # 状态未知时，未收尾的会话可能只是还在跑，先不上报
                logger.debug("状态未知，跳过未收尾会话 %s", analysis.session_id)
                continue
            matched.append(analysis)

        if settings.report_only_new:
            to_report = [item for item in matched if self._state.should_report(item.session_id, item.signature)]
        else:
            to_report = list(matched)

        result.matched = matched
        result.reported = to_report

        # 5) 上报
        payload = build_payload(
            settings=settings,
            sessions=to_report,
            scan_at=started_at,
            scan_id=scan_id,
        )
        result.payload = payload

        if not to_report:
            logger.info("本轮无新增命中会话（命中 %s，全部已上报过）", len(matched))
            result.report = None
            result.finished_at = int(time.time() * 1000)
            self._state.mark_scan(started_at=started_at, finished_at=result.finished_at, window_start=window_start)
            await self._persist_state()
            return result

        result.report = await self._reporter.send(payload, dry_run=dry_run)

        # 5b) 采集数据写入 session-manager（TDSQL / MySQL）
        effective_dry_run = settings.report_dry_run if dry_run is None else dry_run
        if self._manager.enabled and not effective_dry_run:
            if not settings.sandbox_id.strip():
                # sandboxId 是入库必填项：与其让接口返回 400，不如本地直接给出可诊断的错误
                result.storage = SendResult(
                    ok=False,
                    error=(
                        "sandboxId 未配置（环境变量 TESTAGENT_CLOUD_SERVICE_ID 为空），"
                        "已跳过写入 session-manager。请设置后重启采集服务"
                    ),
                )
                logger.error(
                    "采集数据未写入 session-manager：TESTAGENT_CLOUD_SERVICE_ID 为空（本轮 %s 个会话）",
                    len(to_report),
                )
            else:
                result.storage = await self._manager.submit_sessions(
                    to_report,
                    scan_id=scan_id,
                    sandbox_id=settings.sandbox_id,
                    collected_at=started_at,
                )
                if not result.storage.ok:
                    logger.error(
                        "采集数据写入 session-manager 失败: %s%s",
                        result.storage.error,
                        f" | 响应体: {result.storage.response_body}" if result.storage.response_body else "",
                    )
        else:
            result.storage = SendResult(ok=True, skipped=True, dry_run=True)

        result.finished_at = int(time.time() * 1000)

        if result.report.ok and result.storage.ok:
            reported_at = result.finished_at
            for item in to_report:
                self._state.mark_reported(
                    session_id=item.session_id,
                    signature=item.signature,
                    match_types=list(item.match_types),
                    reported_at=reported_at,
                )
            self._state.mark_scan(started_at=started_at, finished_at=reported_at, window_start=window_start)
        else:
            # 上报失败不推进水位线，下一轮重新覆盖同一窗口
            self._state.mark_scan(started_at=started_at, finished_at=None, window_start=None)
            logger.warning("本轮上报失败，水位线保持不变，下一轮重试")

        await self._persist_state()
        return result

    async def _analyze_all(
        self,
        candidates: list[dict[str, Any]],
        *,
        result: ScanResult,
        abnormal_rules: tuple[PatternRule, ...] = ABNORMAL_RULES,
        success_rules: tuple[PatternRule, ...] = SUCCESS_RULES,
        tool_error_rate_threshold: float | None = None,
    ) -> list[SessionAnalysis]:
        settings = self._settings
        # threshold 规则（工具错误率≥阈值）来自 session-manager 时覆盖本地配置
        effective_threshold = (
            tool_error_rate_threshold
            if tool_error_rate_threshold is not None
            else settings.tool_error_rate_threshold
        )
        semaphore = asyncio.Semaphore(settings.agent_concurrency)
        analyses: list[SessionAnalysis] = []

        async def worker(item: dict[str, Any]) -> SessionAnalysis | None:
            session_id = str(item.get("id") or "")
            async with semaphore:
                try:
                    archive = await self._client.export_session(session_id)
                except AgentApiError as exc:
                    result.fetch_errors += 1
                    logger.warning("拉取会话 %s 失败: %s", session_id, exc)
                    return None
                try:
                    return analyze_session(
                        archive,
                        sandbox_id=settings.sandbox_id,
                        tool_error_rate_threshold=effective_threshold,
                        min_tool_calls=settings.min_tool_calls,
                        text_scan_limit=settings.text_scan_limit,
                        abnormal_rules=abnormal_rules,
                        success_rules=success_rules,
                    )
                except Exception as exc:  # 单条脏数据不影响整轮扫描
                    result.analyze_errors += 1
                    logger.exception("分析会话 %s 失败: %s", session_id, exc)
                    return None

        for analysis in await asyncio.gather(*(worker(item) for item in candidates)):
            if analysis is not None:
                analyses.append(analysis)

        result.sessions_analyzed = len(analyses)
        return analyses

    async def _load_rules(self) -> tuple[tuple[PatternRule, ...], tuple[PatternRule, ...], float | None, str, int]:
        """按 ``RULES_SOURCE`` 读取采集规则。

        * ``builtin``：仅内置规则；
        * ``manager``（默认）：``GET /api/v1/rules?enabledOnly=true``，拉取失败或
          为空时回退内置；
        * ``merged``：内置 + 远端合并（同名以内置为准）。

        返回 ``(abnormal_rules, success_rules, rate_threshold, source_label, total_count)``；
        ``rate_threshold`` 为 session-manager 下发的工具错误率阈值（threshold 规则），
        没有则为 None（沿用本地配置）。计数不含 threshold 规则。
        """

        settings = self._settings
        builtin_total = len(ABNORMAL_RULES) + len(SUCCESS_RULES)
        if settings.rules_source == "builtin" or not self._manager.enabled:
            return ABNORMAL_RULES, SUCCESS_RULES, None, "builtin", builtin_total

        try:
            remote = await self._manager.fetch_enabled_rules()
        except (ManagerApiError, Exception) as exc:  # noqa: BLE001
            logger.warning("从 session-manager 拉取规则失败，本轮回退内置规则: %s", exc)
            return ABNORMAL_RULES, SUCCESS_RULES, None, "builtin(fallback)", builtin_total

        remote_abnormal = remote.abnormal
        remote_success = remote.success
        rate_threshold = remote.tool_error_rate_threshold

        if settings.rules_source == "merged":
            merged_names = {r.name for r in (*ABNORMAL_RULES, *SUCCESS_RULES)}
            extra = tuple(r for r in remote.pattern_rules if r.name not in merged_names)
            abnormal = ABNORMAL_RULES + tuple(r for r in extra if r.category == "abnormal")
            success = SUCCESS_RULES + tuple(r for r in extra if r.category == "success")
            return abnormal, success, rate_threshold, "merged", len(abnormal) + len(success)

        if not remote.pattern_rules and rate_threshold is None:
            logger.warning("session-manager 未返回任何启用的规则，本轮回退内置规则")
            return ABNORMAL_RULES, SUCCESS_RULES, None, "builtin(fallback)", builtin_total

        # 某一类为空时保留内置兜底，避免异常判定被清空
        abnormal = remote_abnormal or ABNORMAL_RULES
        success = remote_success or SUCCESS_RULES
        if rate_threshold is not None:
            logger.info("工具错误率阈值来自 session-manager: %s（本地配置 %s）", rate_threshold, settings.tool_error_rate_threshold)
        return abnormal, success, rate_threshold, "manager", len(abnormal) + len(success)

    async def _persist_state(self) -> None:
        try:
            await self._state.save()
        except OSError as exc:
            logger.error("保存状态失败: %s", exc)

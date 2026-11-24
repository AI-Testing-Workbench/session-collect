"""扫描编排：拉取会话 → 分析 → 去重 → 回调上报。

命中判定由三类采集规则驱动，任一命中即采集入库：

* 状态规则（``state``）：会话终结状态严格按 testagent-core / testagent-kilo 的
  IdleReason 语义判定（completed / user_abort / error / unfinished），不靠正则文本；
* 正则规则（``abnormal`` / ``success``）：文本证据匹配；
* 数据规则（``threshold``）：结构化指标按固定数据规范比较（如工具错误率≥5%）。

一次扫描的完整流程：

1. 用状态水位线（上次成功扫描完成时间 − 重叠窗口，首次为 ``lookback`` 小时）算出
   ``window_start``；开启 ``scan_same_day_only`` 时下界再钳到**当天本地 00:00**；
2. 从 session-manager 读取启用的状态规则、正则规则与数据规则；没有规则就不命中；
3. ``GET /session?start=window_start`` 拉取该时间窗内更新过的会话；
4. ``GET /session/status`` 仅过滤仍在 busy/retry 的会话（未完成数据的安全门，不是命中判定）；
5. 并发 ``GET /session/{id}/export`` 拉取消息，对全量候选会话按三类规则分析；
6. 按规则命中签名去重，组装 ``{sandboxId, sessionIds, sessions...}`` 并 POST 到回调地址；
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
from .manager_client import FetchedRules, ManagerClient
from .metric_rules import MetricRule
from .models import ScanResult, SendResult, SessionAnalysis
from .patterns import PatternRule
from .session_state import StateRule
from .process_auth import find_sandbox_id
from .reporter import CallbackReporter, build_payload
from .state import StateStore
from .timeutil import local_day_start_ms

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 20


def _aggregate_send(previous: SendResult | None, current: SendResult) -> SendResult:
    """聚合同一字段的多批上报结果：全成功才 ok，累计 attempts，保留首个错误。"""
    if previous is None:
        return current
    return SendResult(
        ok=previous.ok and current.ok,
        skipped=previous.skipped and current.skipped,
        dry_run=previous.dry_run or current.dry_run,
        status_code=current.status_code if current.status_code else previous.status_code,
        attempts=previous.attempts + current.attempts,
        error=previous.error or current.error,
        response_body=previous.response_body or current.response_body,
    )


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

        # 0) 采集规则：session-manager 接口读取；状态/正则/数据规则任一命中即采集
        rules = await self._load_rules()
        result.rules_count = rules.total_count

        # 1) 分页拉全窗口内的会话（cursor 翻页，不再受单页 limit 截断）
        try:
            sessions = await self._client.list_sessions_paged(since_ms=window_start)
        except AgentApiError as exc:
            result.error = f"拉取会话列表失败: {exc}"
            result.finished_at = int(time.time() * 1000)
            logger.error(result.error)
            return result

        if len(sessions) > settings.scan_max_sessions:
            logger.warning(
                "窗口内会话数 %s 超过 SCAN_MAX_SESSIONS=%s，本轮先处理最早的 %s 条，其余下一轮继续",
                len(sessions),
                settings.scan_max_sessions,
                settings.scan_max_sessions,
            )
            sessions = sessions[: settings.scan_max_sessions]
        result.sessions_listed = len(sessions)

        # 水位线按 updated 推进：升序处理，才能让"已处理到的最大 updated"单调前移；
        # 超过上限时保留最早的一批，避免旧会话被永久跳过。
        sessions.sort(key=lambda item: self._session_updated(item))

        # 2) 过滤仍在运行的会话（采集安全门，不是命中判定）
        status_map, _ = await self._client.session_status()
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
            state_rules=rules.states,
            abnormal_rules=rules.abnormal,
            success_rules=rules.success,
            metric_rules=rules.metrics,
        )

        # 4) 过滤 & 去重：命中由三类规则决定（状态规则为主），busy 已在步骤 2 排除
        matched: list[SessionAnalysis] = [item for item in analyses if item.matched]
        # analyses 已按候选会话的 updated 升序生成，matched 保持该顺序。
        result.matched = matched

        # 4a) 回调与入库各自独立判重：半成功时只补失败的一侧，不重复另一侧。
        if settings.report_only_new:
            to_report = [item for item in matched if self._state.should_report(item.session_id, item.signature)]
            to_store = [item for item in matched if self._state.needs_store(item.session_id, item.signature)]
        else:
            to_report = list(matched)
            to_store = list(matched)
        # reported 表示本轮实际送出的会话（回调或入库任一需要即计入），
        # 半成功时下一轮只重试失败侧，也会再次计入。
        result.reported = list({item.session_id: item for item in (*to_report, *to_store)}.values())

        if not to_report and not to_store:
            logger.info("本轮无待上报/待入库会话（命中 %s，均已成功处理）", len(matched))
            result.report = None
            result.finished_at = int(time.time() * 1000)
            self._state.mark_scan(started_at=started_at, finished_at=result.finished_at, window_start=window_start)
            await self._persist_state()
            return result

        # 5) 按批上报回调 + 入库，逐批推进水位线；两侧成功标记独立记录。
        effective_dry_run = settings.report_dry_run if dry_run is None else dry_run
        all_ok = await self._report_batches(
            to_report=to_report,
            to_store=to_store,
            effective_dry_run=effective_dry_run,
            scan_id=scan_id,
            started_at=started_at,
            result=result,
        )

        result.finished_at = int(time.time() * 1000)
        if all_ok:
            self._state.mark_scan(started_at=started_at, finished_at=result.finished_at, window_start=window_start)
        else:
            # 有失败批次：不整体重置水位线（已成功批次的 mark_progress 已逐批推进），
            # 只记录本轮未干净完成，下一轮从已处理到的 updated 继续覆盖。
            self._state.mark_scan(started_at=started_at, finished_at=None, window_start=None)
            logger.warning("本轮存在失败批次，水位线停在已成功处理的位置，下一轮继续重试")

        await self._persist_state()
        return result

    def _session_updated(self, item: dict[str, Any]) -> int:
        """提取会话 updated（毫秒）用于排序；缺失视为 0。"""
        time_info = item.get("time")
        if isinstance(time_info, dict):
            raw = time_info.get("updated")
            if isinstance(raw, (int, float)) and raw > 0:
                return int(raw)
        return 0

    async def _report_batches(
        self,
        *,
        to_report: list[SessionAnalysis],
        to_store: list[SessionAnalysis],
        effective_dry_run: bool,
        scan_id: str,
        started_at: int,
        result: ScanResult,
    ) -> bool:
        """按批上报回调与入库，逐批推进水位线。

        返回是否所有批次都成功。回调与入库的 ``SendResult`` 取各批聚合结果
        （全成功才 ok=True，记录累计 attempts 与首个错误）；命中列表取并集
        作为 ``result.reported``，payload 取各批 payload 的合并预览。
        """
        settings = self._settings
        batch_size = max(1, settings.report_batch_size)

        # 以会话 id 对齐回调与入库分组：两者列表顺序一致（都来自 matched 的子序列）。
        report_batches = [to_report[i : i + batch_size] for i in range(0, len(to_report), batch_size)]
        store_batches = [to_store[i : i + batch_size] for i in range(0, len(to_store), batch_size)]
        batch_count = max(len(report_batches), len(store_batches))
        result.report_batches = batch_count

        all_ok = True
        merged_payload: dict[str, Any] | None = None

        for index in range(batch_count):
            report_batch = report_batches[index] if index < len(report_batches) else []
            store_batch = store_batches[index] if index < len(store_batches) else []

            batch_ok = True
            batch_updated = 0

            # --- 回调上报 ---
            if report_batch:
                payload = build_payload(
                    settings=settings,
                    sessions=report_batch,
                    scan_at=started_at,
                    scan_id=scan_id,
                )
                merged_payload = payload if merged_payload is None else merged_payload
                send = await self._reporter.send(payload, dry_run=effective_dry_run)
                result.report = _aggregate_send(result.report, send)
                if send.ok:
                    now = int(time.time() * 1000)
                    for item in report_batch:
                        self._state.mark_reported(
                            session_id=item.session_id,
                            signature=item.signature,
                            match_types=list(item.match_types),
                            reported_at=now,
                        )
                    batch_updated = max(batch_updated, *(item.updated_at or 0 for item in report_batch))
                else:
                    batch_ok = False
                    all_ok = False

            # --- 写入 session-manager ---
            if store_batch:
                store = await self._store_batch(store_batch, effective_dry_run, scan_id, started_at)
                result.storage = _aggregate_send(result.storage, store)
                if store.ok:
                    now = int(time.time() * 1000)
                    for item in store_batch:
                        self._state.mark_stored(
                            session_id=item.session_id,
                            signature=item.signature,
                            match_types=list(item.match_types),
                            stored_at=now,
                        )
                    batch_updated = max(batch_updated, *(item.updated_at or 0 for item in store_batch))
                else:
                    batch_ok = False
                    all_ok = False

            if batch_ok and batch_updated > 0:
                self._state.mark_progress(processed_updated=batch_updated)
                # 逐批落盘：中途崩溃也不丢已成功批次的进度
                await self._persist_state()

        if merged_payload is not None:
            result.payload = merged_payload
        return all_ok

    async def _store_batch(
        self,
        sessions: list[SessionAnalysis],
        effective_dry_run: bool,
        scan_id: str,
        started_at: int,
    ) -> SendResult:
        """把一批会话写入 session-manager。"""
        settings = self._settings
        if not self._manager.enabled or effective_dry_run:
            return SendResult(ok=True, skipped=True, dry_run=True)
        if not settings.sandbox_id.strip():
            return SendResult(
                ok=False,
                error=(
                    "sandboxId 未配置（环境变量 TESTAGENT_CLOUD_SERVICE_ID 为空），"
                    "已跳过写入 session-manager。请设置后重启采集服务"
                ),
            )
        store = await self._manager.submit_sessions(
            sessions,
            scan_id=scan_id,
            sandbox_id=settings.sandbox_id,
            collected_at=started_at,
        )
        if not store.ok:
            logger.error(
                "采集数据写入 session-manager 失败: %s%s",
                store.error,
                f" | 响应体: {store.response_body}" if store.response_body else "",
            )
        return store

    async def _analyze_all(
        self,
        candidates: list[dict[str, Any]],
        *,
        result: ScanResult,
        state_rules: tuple[StateRule, ...] = (),
        abnormal_rules: tuple[PatternRule, ...] = (),
        success_rules: tuple[PatternRule, ...] = (),
        metric_rules: tuple[MetricRule, ...] = (),
    ) -> list[SessionAnalysis]:
        settings = self._settings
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
                        text_scan_limit=settings.text_scan_limit,
                        state_rules=state_rules,
                        abnormal_rules=abnormal_rules,
                        success_rules=success_rules,
                        metric_rules=metric_rules,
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

    async def _load_rules(self) -> FetchedRules:
        """从 session-manager 读取启用的状态/正则/数据规则。

        没有启用 manager、拉取失败或远端没有启用规则时返回空规则集，本轮不命中
        任何会话；本服务不内置、不回退任何规则。
        """

        if not self._manager.enabled:
            logger.warning("session-manager 未启用（MANAGER_ENABLED=false），没有采集规则，本轮不会命中任何会话")
            return FetchedRules()
        try:
            rules = await self._manager.fetch_enabled_rules()
        except Exception as exc:  # noqa: BLE001 - 拉取失败不阻断本轮，只是没有规则
            logger.warning("从 session-manager 拉取规则失败，本轮不命中任何会话: %s", exc)
            return FetchedRules()
        if not rules:
            logger.warning("session-manager 未返回任何启用的采集规则，本轮不命中任何会话")
        return rules

    async def _persist_state(self) -> None:
        try:
            await self._state.save()
        except OSError as exc:
            logger.error("保存状态失败: %s", exc)

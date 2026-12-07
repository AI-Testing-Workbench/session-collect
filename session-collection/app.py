"""session-collection HTTP 服务与调度线程（纯标准库）。"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from agent import AgentApiError, AgentClient
from config import Settings
from response import fail, ok
from rules import EffectiveInterval, ManageClient, RuleCache
from scanner import BackfillRangeError, RunStats, ScanInProgress, Scanner, fmt_time, time_window
from state import DailyState

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Runtime:
    settings: Settings
    agent: AgentClient
    manage: ManageClient
    cache: RuleCache
    state: DailyState
    scanner: Scanner
    started_at: float
    last_scan_at: str | None = None
    last_kind: str | None = None
    last_stats: RunStats | None = None
    last_error: str | None = None
    last_end_ms: int | None = None
    last_scan_monotonic: float | None = None
    next_scan_monotonic: float | None = None
    _active_interval: int | None = None
    _run_retry_monotonic: float | None = None
    _scan_retry_monotonic: float | None = None
    _scan_seq: int = 0
    _seq_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _threads: list[threading.Thread] | None = field(default=None, repr=False)

    def next_scan_seq(self) -> int:
        """为每次采集分配进程内递增序号，用于把触发与采集开始/结束日志对齐。"""
        with self._seq_lock:
            self._scan_seq += 1
            return self._scan_seq

    def record(self, stats: RunStats, kind: str) -> None:
        self.last_scan_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.last_kind = kind
        self.last_stats = stats
        self.last_error = None
        if kind != "backfill":
            self.last_end_ms = stats.window_end_ms

    @property
    def running(self) -> bool:
        return self.scanner.lock.locked()

    @property
    def scan_interval(self) -> EffectiveInterval:
        """本轮生效的扫描间隔（规则动态值，未命中规则时用配置默认值）。"""
        return self.cache.effective_interval(self.settings.scan_interval_seconds)

    @property
    def next_scan_at(self) -> str:
        interval = max(60, self.scan_interval.seconds)
        due = self.next_scan_monotonic
        remaining = interval if due is None else max(0.0, due - time.monotonic())
        return fmt_time(int((time.time() + remaining) * 1000))

    def start_workers(self) -> None:
        if self._threads:
            return
        self._threads = [
            threading.Thread(target=self._rule_worker, name="rule-worker", daemon=True),
            threading.Thread(target=self._scan_worker, name="scan-worker", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _rule_worker(self) -> None:
        while True:
            started = time.monotonic()
            try:
                self.cache.refresh(wait=self.settings.rule_poll_wait_seconds)
            except Exception as exc:  # noqa: BLE001
                logger.warning("规则轮询异常: %s", exc)
            took = time.monotonic() - started
            if self.cache.changed or self.cache.pending_runs() or self.cache.pending_scans():
                # 规则/执行令牌已变化：立即再次拉取（长轮询会继续挂起等待下一次变化）
                continue
            wait = self.settings.rule_poll_wait_seconds
            if wait <= 0 or took < wait * 0.5:
                # 未开启长轮询或 manage 不支持长轮询（立即返回）：回到固定间隔
                time.sleep(self.settings.rule_poll_seconds)

    def _scan_worker(self) -> None:
        # 按当前生效间隔倒计时；规则热加载改变间隔时，立即按新间隔采集一次。
        # 关键：due 是独立的“下一次触发时刻”，首次由启动时刻+间隔确定；
        # 不能每轮用 now 当基准，否则倒计时会被反复重置为完整间隔，永不触发。
        if self.settings.scan_on_start:
            self._scheduled_scan()
        while True:
            if self.cache.pending_runs() and (
                self._run_retry_monotonic is None or time.monotonic() >= self._run_retry_monotonic
            ):
                self._requested_scan()
                continue
            if self.cache.pending_scans() and (
                self._scan_retry_monotonic is None or time.monotonic() >= self._scan_retry_monotonic
            ):
                self._requested_session()
                continue
            current = self.scan_interval
            interval = max(60, current.seconds)
            now = time.monotonic()
            due = self.next_scan_monotonic
            if due is None:
                # 首次进入：先建立 due 基准，等待一个完整间隔
                self.next_scan_monotonic = now + interval
                self._active_interval = interval
                due = self.next_scan_monotonic
                if current.rule_id:
                    # 启动时已命中规则：按规则间隔立即采集一次
                    logger.info("启动命中规则间隔 %d 秒，立即触发一次采集", interval)
                    self._scheduled_scan()
                    continue
            elif self._active_interval != interval:
                # 规则加载改写了间隔：重置计时，并在命中规则时立即采集一次
                if current.rule_id:
                    logger.info(
                        "扫描间隔变化: %s → %d 秒（规则 #%s %s），立即触发一次采集",
                        self._active_interval,
                        interval,
                        current.rule_id,
                        current.rule_name,
                    )
                    self._active_interval = interval
                    self._scheduled_scan()  # finally 会按新间隔重置 due
                else:
                    logger.info("扫描间隔恢复默认: %s → %d 秒", self._active_interval, interval)
                    self._active_interval = interval
                    self.next_scan_monotonic = time.monotonic() + interval
                continue
            if now >= due:
                self._scheduled_scan()
                continue
            time.sleep(min(1.0, due - now))

    def _scheduled_scan(self) -> None:
        # 无论成功失败都推进计时基准，避免失败后忙等
        self.last_scan_monotonic = time.monotonic()
        seq = self.next_scan_seq()
        try:
            interval = self.scan_interval
            logger.info(
                "定时扫描触发: scanSeq=#%d 间隔=%d 秒（%s）",
                seq,
                interval.seconds,
                f"规则 #{interval.rule_id} {interval.rule_name}" if interval.rule_id else "默认配置",
            )
            stats = self.scanner.run_scheduled(last_end_ms=self.last_end_ms, run_id=seq)
            self.record(stats, "scheduled")
        except ScanInProgress:
            self.last_error = "scan in progress"
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            logger.warning("定时扫描失败: %s", exc)
        finally:
            interval = max(60, self.scan_interval.seconds)
            self.next_scan_monotonic = time.monotonic() + interval
            self._active_interval = interval

    def _requested_scan(self) -> None:
        """执行 manage 下发的「立即执行」请求：强制全量扫描当前窗口并回执结果。"""
        pending = self.cache.pending_runs()
        if not pending:
            return
        self.last_scan_monotonic = time.monotonic()
        seq = self.next_scan_seq()
        logger.info(
            "规则立即执行触发: scanSeq=#%d 规则=%s",
            seq,
            ",".join(f"#{rule_id}" for rule_id, _ in pending),
        )
        try:
            stats = self.scanner.run_scheduled(last_end_ms=self.last_end_ms, kind="requested", force=True, run_id=seq)
            self.record(stats, "requested")
            self._run_retry_monotonic = None
            self.ack_runs(pending, stats, "done")
        except ScanInProgress:
            self._run_retry_monotonic = time.monotonic() + 5.0
            logger.info("规则立即执行等待：已有采集在执行")
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            self._run_retry_monotonic = time.monotonic() + 30.0
            logger.warning("规则立即执行失败: %s", exc)
            self.ack_runs(pending, None, "failed", str(exc))
        finally:
            interval = max(60, self.scan_interval.seconds)
            self.next_scan_monotonic = time.monotonic() + interval
            self._active_interval = interval

    def ack_runs(self, pending: list[tuple[str, str]], stats: RunStats | None, status: str, error: str = "") -> None:
        """把执行结果回执给 manage；回执失败也标记已处理，避免反复重扫。"""
        payload = stats.to_json() if stats is not None else {}
        for rule_id, token in pending:
            try:
                self.manage.ack_rule_run(
                    rule_id=rule_id,
                    token=token,
                    sandbox_id=self.settings.sandbox_id,
                    status=status,
                    stats=payload,
                    error=error,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("规则执行回执失败 #%s: %s", rule_id, exc)
            finally:
                self.cache.mark_run_done(rule_id, token)

    def _requested_session(self) -> None:
        """执行 manage 下发的按会话扫描：导出该会话、筛成功工具调用并回执。"""
        pending = self.cache.pending_scans()
        if not pending:
            return
        scan_id, item = pending[0]
        session_id = item.get("sessionId") or ""
        self.last_scan_monotonic = time.monotonic()
        seq = self.next_scan_seq()
        logger.info("会话扫描触发: scanSeq=#%d scan=#%s session=%s", seq, scan_id, session_id)
        try:
            stats = self.scanner.run_session(session_id)
            self.last_kind = "session"
            self.last_error = None
            self.last_scan_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._scan_retry_monotonic = None
            self.ack_scans([(scan_id, item)], stats, "done")
        except ScanInProgress:
            self._scan_retry_monotonic = time.monotonic() + 5.0
            logger.info("会话扫描等待：已有采集在执行")
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            self._scan_retry_monotonic = time.monotonic() + 30.0
            logger.warning("会话扫描失败: %s", exc)
            self.ack_scans([(scan_id, item)], None, "failed", str(exc))
        finally:
            interval = max(60, self.scan_interval.seconds)
            self.next_scan_monotonic = time.monotonic() + interval
            self._active_interval = interval

    def ack_scans(
        self,
        pending: list[tuple[str, dict[str, str]]],
        stats: dict[str, Any] | None,
        status: str,
        error: str = "",
    ) -> None:
        """把会话扫描结果回执给 manage；回执失败也标记已处理，避免反复重扫。"""
        payload = stats if stats is not None else {}
        for scan_id, item in pending:
            token = item.get("token") or ""
            try:
                self.manage.ack_scan(
                    scan_id=scan_id,
                    sandbox_id=self.settings.sandbox_id,
                    status=status,
                    stats=payload,
                    collection_id=str(payload.get("collectionId") or ""),
                    error=error,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("会话扫描回执失败 #%s: %s", scan_id, exc)
            finally:
                self.cache.mark_scan_done(scan_id, token)

    def health_json(self) -> dict[str, Any]:
        interval = self.scan_interval
        return {
            "status": "ok",
            "sandboxId": self.settings.sandbox_id,
            "userId": self.settings.user_id,
            "rules": len(self.cache.snapshot()),
            "ruleUpdatedAt": self.cache.last_ok_at,
            "scanIntervalSeconds": max(60, interval.seconds),
            "scanIntervalRuleId": interval.rule_id,
            "lastScanAt": self.last_scan_at,
            "nextScanAt": self.next_scan_at,
            "running": self.running,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def status_json(self) -> dict[str, Any]:
        interval = self.scan_interval
        return {
            "running": self.running,
            "scanIntervalSeconds": max(60, interval.seconds),
            "scanIntervalRuleId": interval.rule_id,
            "scanIntervalRuleName": interval.rule_name,
            "lastScanAt": self.last_scan_at,
            "lastKind": self.last_kind,
            "lastStats": self.last_stats.to_json() if self.last_stats else None,
            "lastError": self.last_error,
            "ruleUpdatedAt": self.cache.last_ok_at,
            "pendingRunRequests": len(self.cache.pending_runs()),
            "pendingScanRequests": len(self.cache.pending_scans()),
        }


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "y", "t"}:
        return True
    if text in {"0", "false", "no", "off", "n", "f", ""}:
        return False
    return default


def create_runtime(settings: Settings | None = None, **overrides: Any) -> Runtime:
    settings = settings or Settings.from_env()
    agent = overrides.get("agent") or AgentClient(settings)
    manage = overrides.get("manage") or ManageClient(settings)
    cache = overrides.get("cache") or RuleCache(settings, manage)
    state = overrides.get("state") or DailyState(settings.state_dir, dedup_by_updated=settings.dedup_by_updated)
    scanner = overrides.get("scanner") or Scanner(
        settings=settings, agent=agent, cache=cache, state=state, manage=manage
    )
    return Runtime(
        settings=settings,
        agent=agent,
        manage=manage,
        cache=cache,
        state=state,
        scanner=scanner,
        started_at=time.time(),
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "session-collection/1.0"

    @property
    def runtime(self) -> Runtime:
        return self.server.runtime  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if method == "GET" and path == "/health":
                return self._send_json(200, ok(self.runtime.health_json()))
            if method == "GET" and path == "/api/v1/status":
                return self._send_json(200, ok(self.runtime.status_json()))
            if method == "GET" and path == "/api/v1/rules":
                return self._send_json(200, ok(self.runtime.cache.as_json()))
            if method == "POST" and path == "/api/v1/scan":
                return self._scan()
            if method == "POST" and path == "/api/v1/backfill":
                return self._backfill()
            raise ApiError(404, "NOT_FOUND", f"未知接口: {method} {path}")
        except ApiError as exc:
            self._send_json(exc.status, fail(exc.code, exc.message))
        except ScanInProgress as exc:
            self._send_json(409, fail("SCAN_IN_PROGRESS", str(exc)))
        except (BackfillRangeError, ValueError) as exc:
            self._send_json(400, fail("VALIDATION_ERROR", str(exc)))
        except AgentApiError as exc:
            # agent 侧故障（含鉴权失败）单独映射，避免被包成笼统的 500 INTERNAL_ERROR
            self._send_json(502, fail("AGENT_ERROR", str(exc)))
        except Exception as exc:  # noqa: BLE001
            logger.exception("处理请求失败: %s %s", method, path)
            self._send_json(500, fail("INTERNAL_ERROR", str(exc)))

    def _scan(self) -> None:
        body = self._read_json()
        # 手动扫描前先刷新规则，保证刚定义/修改的规则立即生效；
        # 同一轮里顺带处理排队中的「立即执行」请求，并回执结果。
        self.runtime.cache.refresh()
        pending = self.runtime.cache.pending_runs()
        stats = self.runtime.scanner.run_scheduled(
            last_end_ms=self.runtime.last_end_ms,
            force=_bool(body.get("force"), False) or bool(pending),
            run_id=self.runtime.next_scan_seq(),
        )
        self.runtime.record(stats, "manual")
        self.runtime.ack_runs(pending, stats, "done")
        self._send_json(200, ok(stats.to_json()))

    def _backfill(self) -> None:
        body = self._read_json()
        start_ms, end_ms = time_window(
            body.get("startTime"),
            body.get("endTime"),
            self.runtime.settings.max_backfill_hours,
        )
        stats = self.runtime.scanner.run_once(
            start_ms=start_ms,
            end_ms=end_ms,
            dry_run=_bool(body.get("dryRun"), False),
            kind="backfill",
            ignore_dedup=True,
            write_dedup=False,
            run_id=self.runtime.next_scan_seq(),
        )
        self.runtime.record(stats, "backfill")
        self._send_json(200, ok(stats.to_json()))

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        length = int(raw_length) if raw_length and raw_length.isdigit() else 0
        body = self.rfile.read(length) if length else b""
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, "VALIDATION_ERROR", "请求体不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "VALIDATION_ERROR", "请求体必须是 JSON 对象")
        return data

    def _send_json(self, status: int, payload: Any) -> None:
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def create_server(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    settings = settings or Settings.from_env()
    runtime = runtime or create_runtime(settings)
    server = ThreadingHTTPServer(
        (host or settings.service_host, port if port is not None else settings.service_port), Handler
    )
    server.runtime = runtime  # type: ignore[attr-defined]
    return server


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(process)d/%(threadName)s] %(name)s | %(message)s",
    )
    settings = Settings.from_env()
    runtime = create_runtime(settings)
    runtime.cache.refresh()
    runtime.start_workers()
    server = create_server(settings, runtime=runtime)
    logger.info("session-collection 启动: http://%s:%s", settings.service_host, settings.service_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.shutdown()


if __name__ == "__main__":
    run()

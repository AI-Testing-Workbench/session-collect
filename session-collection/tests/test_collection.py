"""session-collection 单元测试：匹配、去重、补采、规则缓存与 HTTP 接口。"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import AgentApiError, AgentClient  # noqa: E402
from app import create_runtime, create_server  # noqa: E402
from config import Settings, _env_bool  # noqa: E402
from rules import ManageClient, Rule, RuleCache, compile_rule  # noqa: E402
from scanner import (  # noqa: E402
    SCAN_LIMIT,
    RunStats,
    Scanner,
    analyze,
    session_row,
    time_window,
    to_row,
    tool_messages,
)
from state import DailyState  # noqa: E402


def make_rule(
    rule_id: str, name: str, pattern: str, sandbox_ids: str = "", schedule_iterval: int = 0
) -> Rule:
    return Rule(
        id=rule_id,
        name=name,
        pattern=pattern,
        sandbox_ids=sandbox_ids,
        schedule_iterval=schedule_iterval,
        regex=re.compile(pattern),
        compiled_at="2026-11-26 15:00:00",
    )


def make_archive(session_id: str, title: str, *, text: str = "", output: str = "") -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"id": "prt_text", "type": "text", "text": text})
    if output:
        parts.append({"id": "prt_tool", "type": "tool", "state": {"output": output}})
    return {
        "info": {"id": session_id, "title": title},
        "messages": [{"info": {"id": "msg_1", "role": "assistant"}, "parts": parts}],
    }


class FakeAgent:
    def __init__(self, sessions: list[dict[str, Any]], archives: dict[str, dict[str, Any]]) -> None:
        self.sessions = sessions
        self.archives = archives
        self.status_map: dict[str, dict[str, Any]] = {}
        self.export_calls: list[str] = []

    def list_sessions_paged(self, *, since_ms: int, end_ms: int | None = None, page_size: int = 100, **_: Any):
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in self.sessions:
            session_id = str(item.get("id") or "")
            updated = int(item.get("time", {}).get("updated") or 0)
            if not session_id or session_id in seen:
                continue
            if updated < since_ms or (end_ms is not None and updated > end_ms):
                continue
            seen.add(session_id)
            items.append(item)
        return items, True

    def session_status(self):
        return self.status_map, True

    def export_session(self, session_id: str) -> dict[str, Any]:
        self.export_calls.append(session_id)
        return self.archives[session_id]


class FakeManage:
    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self.rules = rules or []
        self.stored: list[dict[str, Any]] = []
        self.acked: list[dict[str, Any]] = []
        self.version = "v1"
        self.fail = False
        self.scans: list[dict[str, Any]] = []
        self.acked_scans: list[dict[str, Any]] = []

    def get_rules(self) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("manage down")
        return self.rules

    def get_rules_versioned(
        self, *, wait: int = 0, version: str = ""
    ) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
        if self.fail:
            raise RuntimeError("manage down")
        return self.rules, self.version, self.scans

    def store_collections(self, *, sandbox_id: str, user_id: str, rows: list[dict[str, Any]]):
        if self.fail:
            raise RuntimeError("store down")
        for row in rows:
            self.stored.append({"sandboxId": sandbox_id, "userId": user_id, **row})
        ids = [f"col-{index + 1}" for index in range(len(rows))]
        return {
            "accepted": len(rows),
            "inserted": len(rows),
            "updated": 0,
            "failed": 0,
            "failures": [],
            "ids": ids,
        }

    def ack_rule_run(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("ack down")
        self.acked.append(kwargs)
        return {}

    def ack_scan(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("ack down")
        self.acked_scans.append(kwargs)
        return {}


class CollectionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            service_host="127.0.0.1",
            service_port=0,
            sandbox_id="sb-1",
            user_id="u-1",
            state_dir=Path(self.tmp.name),
            manage_base_url="http://127.0.0.1:1",
            scan_user_text=False,
            scan_reasoning=False,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def build_runtime(self, agent: FakeAgent, manage: FakeManage, *, rules: tuple[Rule, ...] = ()):
        cache = RuleCache(self.settings, manage)
        cache._snapshot = rules  # type: ignore[attr-defined]
        state = DailyState(self.settings.state_dir, dedup_by_updated=self.settings.dedup_by_updated)
        scanner = Scanner(
            settings=self.settings,
            agent=agent,
            cache=cache,
            state=state,
            manage=manage,
        )
        return create_runtime(
            self.settings, agent=agent, manage=manage, cache=cache, state=state, scanner=scanner
        )

    # ------------------------------------------------------------------ #
    def test_sandbox_filter_and_rule_cache(self) -> None:
        self.assertIsNotNone(compile_rule({"id": "r1", "name": "n", "pattern": "x"}, "sb-1"))
        self.assertIsNone(compile_rule({"id": "r2", "name": "n", "pattern": "x", "sandboxIds": "sb-2"}, "sb-1"))
        self.assertIsNotNone(compile_rule({"id": "r3", "name": "n", "pattern": "x", "sandboxIds": "sb-2, sb-1"}, "sb-1"))
        self.assertIsNone(compile_rule({"id": "r4", "name": "n", "pattern": "([a-z"}, "sb-1"))

        manage = FakeManage(
            [
                {"id": "r10", "name": "异常", "pattern": "Traceback", "sandboxIds": ""},
                {"id": "r11", "name": "仅其他沙箱", "pattern": "x", "sandboxIds": "sb-2"},
            ]
        )
        cache = RuleCache(self.settings, manage)
        self.assertEqual(cache.refresh(), 1)
        snapshot = cache.snapshot()
        self.assertEqual(snapshot[0].name, "异常")
        manage.fail = True
        self.assertEqual(cache.refresh(), 1)
        self.assertEqual(cache.snapshot(), snapshot)
        self.assertEqual(cache.as_json()["count"], 1)

    def test_effective_scan_interval(self) -> None:
        def cache_with(raw_rules: list[dict]) -> RuleCache:
            cache = RuleCache(self.settings, FakeManage(raw_rules))
            cache.refresh()
            return cache

        # 无规则 / 有间隔但没配沙箱集合：都用默认
        self.assertEqual(cache_with([]).effective_interval(3600).seconds, 3600)
        self.assertEqual(
            cache_with([{"id": "r1", "name": "n", "pattern": "x", "scheduleIerval": 60}]).effective_interval(
                3600
            ).seconds,
            3600,
        )
        # 配了沙箱且当前沙箱匹配：采用规则间隔
        matched = cache_with(
            [{"id": "r2", "name": "高频", "pattern": "x", "sandboxIds": "sb-1", "scheduleIerval": 60}]
        )
        eff = matched.effective_interval(3600)
        self.assertEqual(eff.seconds, 60)
        self.assertEqual(eff.rule_id, "r2")
        self.assertEqual(eff.rule_name, "高频")
        # 沙箱不匹配：不参与
        self.assertEqual(
            cache_with(
                [{"id": "r3", "name": "其他", "pattern": "x", "sandboxIds": "sb-2", "scheduleIerval": 30}]
            ).effective_interval(3600).seconds,
            3600,
        )
        # 多条匹配取最小间隔
        multi = cache_with(
            [
                {"id": "r4", "name": "A", "pattern": "x", "sandboxIds": "sb-1", "scheduleIerval": 300},
                {"id": "r5", "name": "B", "pattern": "x", "sandboxIds": "sb-1", "scheduleIerval": 90},
            ]
        )
        self.assertEqual(multi.effective_interval(3600).seconds, 90)
        self.assertEqual(multi.effective_interval(3600).rule_id, "r5")

        parsed = compile_rule(
            {"id": "r6", "name": "n", "pattern": "x", "sandboxIds": "sb-1", "scheduleIerval": 120}, "sb-1"
        )
        assert parsed is not None
        self.assertEqual(parsed.schedule_iterval, 120)

        runtime = self.build_runtime(FakeAgent([], {}), FakeManage([]))
        runtime.cache._snapshot = (make_rule("r7", "快", "x", "sb-1", 60),)  # type: ignore[attr-defined]
        status = runtime.status_json()
        self.assertEqual(status["scanIntervalSeconds"], 60)
        self.assertEqual(status["scanIntervalRuleId"], "r7")

    def test_scan_worker_counts_down_without_rule(self) -> None:
        """回归：无规则时按默认间隔倒计时触发（旧 bug 每轮重置 due，永不触发）。"""
        runtime = self.build_runtime(FakeAgent([], {}), FakeManage([]))
        self.assertFalse(runtime.settings.scan_on_start)
        self.assertEqual(runtime.scan_interval.seconds, 3600)

        class StopWorker(BaseException):
            pass

        clock = [100.0]
        sleeps: list[float] = []
        fired: list[float] = []

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def fake_run(*args: Any, **kwargs: Any) -> None:
            fired.append(clock[0])
            raise StopWorker()

        with (
            mock.patch("app.time.monotonic", side_effect=fake_monotonic),
            mock.patch("app.time.sleep", side_effect=fake_sleep),
            mock.patch.object(Scanner, "run_scheduled", side_effect=fake_run),
        ):
            with self.assertRaises(StopWorker):
                runtime._scan_worker()

        self.assertEqual(len(fired), 1)
        self.assertAlmostEqual(fired[0], 3700.0)  # 100 + 默认间隔 3600
        self.assertGreater(len(sleeps), 0)

    def test_startup_rule_interval_triggers_immediate_scan(self) -> None:
        """规则在启动时已命中且带 scheduleIerval：即使 scan_on_start=false 也应立即采集一次。"""
        runtime = self.build_runtime(
            FakeAgent([], {}), FakeManage([]), rules=(make_rule("r1", "x", "x", "sb-1", 60),)
        )
        self.assertFalse(runtime.settings.scan_on_start)

        class StopWorker(BaseException):
            pass

        clock = [100.0]
        fired: list[float] = []

        def fake_run(*args: Any, **kwargs: Any) -> None:
            fired.append(clock[0])
            raise StopWorker()

        with (
            mock.patch("app.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch("app.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)),
            mock.patch.object(Scanner, "run_scheduled", side_effect=fake_run),
        ):
            with self.assertRaises(StopWorker):
                runtime._scan_worker()

        self.assertEqual(len(fired), 1)
        self.assertAlmostEqual(fired[0], 100.0)  # 立即，不等 60 秒

    def test_interval_change_triggers_immediate_scan(self) -> None:
        """运行中规则加载把间隔 3600 → 60：立即采集一次，且下一次 due 按 60 秒重置。"""
        runtime = self.build_runtime(FakeAgent([], {}), FakeManage([]))
        self.assertEqual(runtime.scan_interval.seconds, 3600)

        class StopWorker(BaseException):
            pass

        clock = [100.0]
        fired: list[float] = []
        handed_off = [False]

        def fake_sleep(seconds: float) -> None:
            clock[0] += seconds
            # 第一次 sleep 后模拟规则加载：间隔从 3600 变为 60
            if not handed_off[0]:
                handed_off[0] = True
                runtime.cache._snapshot = (make_rule("r1", "x", "x", "sb-1", 60),)  # type: ignore[attr-defined]

        def fake_run(*args: Any, **kwargs: Any) -> None:
            fired.append(clock[0])
            raise StopWorker()

        with (
            mock.patch("app.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch("app.time.sleep", side_effect=fake_sleep),
            mock.patch.object(Scanner, "run_scheduled", side_effect=fake_run),
        ):
            with self.assertRaises(StopWorker):
                runtime._scan_worker()

        self.assertEqual(len(fired), 1)
        self.assertAlmostEqual(fired[0], 101.0)  # 规则加载后立刻，不等 3600
        self.assertAlmostEqual(runtime.next_scan_monotonic, 161.0)  # 101 + 60
        self.assertEqual(runtime._active_interval, 60)

    def test_next_scan_at_stays_fixed_as_clock_advances(self) -> None:
        """回归：nextScanAt 必须逼近固定 due，不能随时间整体平移。"""
        runtime = self.build_runtime(FakeAgent([], {}), FakeManage([]))
        runtime.next_scan_monotonic = 1060.0
        wall = [1000.0]

        with (
            mock.patch("app.time.monotonic", side_effect=lambda: wall[0]),
            mock.patch("app.time.time", side_effect=lambda: wall[0]),
        ):
            first = runtime.next_scan_at
            wall[0] = 1006.0
            second = runtime.next_scan_at
        self.assertEqual(first, second)

    def test_coords_and_single_row_per_session(self) -> None:
        archive = make_archive(
            "ses_1",
            "冒泡排序实现",
            text="line1\nTraceback error",
            output="请求超时",
        )
        rules = (
            make_rule("r12", "Python 异常堆栈", "Traceback"),
            make_rule("r15", "超时", "超时"),
        )
        hits = analyze(archive, rules, self.settings)
        self.assertEqual([hit.rule_id for hit in hits], ["r12", "r15"])
        row = to_row(archive["info"], hits, "sb-1", "u-1", "2026-11-26 15:00:00")
        assert row is not None
        self.assertEqual(row["ruleIds"], ["r12", "r15"])
        self.assertEqual(row["ruleNames"], ["Python 异常堆栈", "超时"])
        self.assertEqual(len(row["matchCoords"]), 2)
        coord = row["matchCoords"][0]["coords"][0]
        self.assertEqual(coord["field"], "part.text")
        self.assertEqual(coord["messageId"], "msg_1")
        self.assertEqual(coord["partId"], "prt_text")
        self.assertEqual(coord["line"], 2)
        self.assertEqual(coord["column"], 1)
        self.assertEqual(coord["match"], "Traceback")

    def test_coord_limit(self) -> None:
        settings = Settings(max_coords_per_rule=2)
        archive = make_archive("ses_1", "t", text="aaaa")
        hits = analyze(archive, (make_rule("r1", "a", "a"),), settings)
        self.assertEqual(len(hits[0].coords), 2)

    def test_rule_name_latest(self) -> None:
        archive = make_archive("ses_1", "t", text="Traceback")
        old = make_rule("r12", "旧名", "Traceback")
        new = make_rule("r12", "新名", "Traceback")
        row = to_row(archive["info"], analyze(archive, (old,), self.settings), "sb-1", "u-1", "2026-11-26")
        row2 = to_row(archive["info"], analyze(archive, (new,), self.settings), "sb-1", "u-1", "2026-11-26")
        assert row and row2
        self.assertEqual(row["ruleNames"], ["旧名"])
        self.assertEqual(row2["ruleNames"], ["新名"])

    def test_scan_dedup_and_cross_day_cleanup(self) -> None:
        sessions = [
            {"id": "ses_1", "time": {"created": 1, "updated": 1000}},
            {"id": "ses_2", "time": {"created": 1, "updated": 2000}},
        ]
        archives = {
            "ses_1": make_archive("ses_1", "一", text="Traceback"),
            "ses_2": make_archive("ses_2", "二", output="超时"),
        }
        agent = FakeAgent(sessions, archives)
        manage = FakeManage()
        runtime = self.build_runtime(
            agent, manage, rules=(make_rule("r12", "异常", "Traceback"), make_rule("r15", "超时", "超时"))
        )

        stats = runtime.scanner.run_once(start_ms=0, end_ms=9999)
        self.assertEqual((stats.listed, stats.scanned, stats.sessions_hit, stats.rules_hit), (2, 2, 2, 2))
        self.assertEqual(stats.inserted, 2)
        self.assertEqual(len(manage.stored), 2)
        self.assertEqual(len(runtime.state.load()), 2)

        stats = runtime.scanner.run_once(start_ms=0, end_ms=9999)
        self.assertEqual(stats.skipped_dedup, 2)
        self.assertEqual(stats.scanned, 0)

        sessions[0]["time"]["updated"] = 1500
        stats = runtime.scanner.run_once(start_ms=0, end_ms=9999)
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(stats.skipped_dedup, 1)

        old_file = runtime.state.path("2026-11-25")
        old_file.write_text("[]\n", encoding="utf-8")
        runtime.scanner.run_scheduled(last_end_ms=None, now_ms=10_000)
        self.assertFalse(old_file.exists())

    def test_scan_logs_progress(self) -> None:
        sessions = [{"id": "ses_1", "time": {"created": 1, "updated": 1000}}]
        agent = FakeAgent(sessions, {"ses_1": make_archive("ses_1", "t", text="Traceback")})
        manage = FakeManage()
        runtime = self.build_runtime(agent, manage, rules=(make_rule("r12", "异常", "Traceback"),))

        with self.assertLogs("scanner", level="INFO") as captured:
            runtime.scanner.run_once(start_ms=0, end_ms=9999, run_id=7)
        joined = "\n".join(captured.output)
        self.assertIn("采集开始: scanSeq=#7", joined)
        self.assertIn("采集结束: scanSeq=#7", joined)
        self.assertIn("参数说明:", joined)
        self.assertIn("kind=scheduled：定时扫描", joined)
        self.assertIn("- 命中条件：规则需 enabled=1、deleted=0", joined)
        self.assertIn("- 间隔取值：多条命中取最小值", joined)
        self.assertIn("- 触发节奏：首次=启动时刻+间隔", joined)
        self.assertIn("- 举例：规则A(sandboxIds=[sb-1,sb-3], 60s)", joined)
        self.assertIn("dryRun=False：否：匹配后实际写库", joined)
        self.assertNotIn("每小时整点", joined)
        # 参数说明逐行独立记录，单条日志中不应再出现换行拼接
        self.assertTrue(all("\n" not in line for line in captured.output))
        self.assertIn("会话列表拉取完成", joined)
        self.assertIn("会话筛选完成", joined)
        self.assertIn("会话导出完成", joined)
        self.assertIn("规则匹配完成", joined)

    def test_scan_seq_links_trigger_and_run(self) -> None:
        runtime = self.build_runtime(FakeAgent([], {}), FakeManage([]))
        self.assertEqual([runtime.next_scan_seq(), runtime.next_scan_seq()], [1, 2])

        seen: dict[str, Any] = {}

        def fake_run(*, last_end_ms: int | None, run_id: int | None = None, **_: Any) -> RunStats:
            seen["run_id"] = run_id
            return RunStats(window_start_ms=0, window_end_ms=1000)

        with (
            mock.patch.object(Scanner, "run_scheduled", side_effect=fake_run),
            self.assertLogs("app", level="INFO") as captured,
        ):
            runtime._scheduled_scan()

        self.assertEqual(seen["run_id"], 3)
        self.assertIn("定时扫描触发: scanSeq=#3", "\n".join(captured.output))

    def test_backfill_ignores_dedup_and_does_not_write_it(self) -> None:
        sessions = [{"id": "ses_1", "time": {"created": 1, "updated": 1000}}]
        agent = FakeAgent(sessions, {"ses_1": make_archive("ses_1", "t", text="Traceback")})
        manage = FakeManage()
        runtime = self.build_runtime(agent, manage, rules=(make_rule("r12", "异常", "Traceback"),))
        runtime.scanner.run_once(start_ms=0, end_ms=9999)
        record_file = runtime.state.path()
        before = record_file.read_text(encoding="utf-8")

        start, end = time_window(0, 9999, 168)
        stats = runtime.scanner.run_once(
            start_ms=start, end_ms=end, kind="backfill", ignore_dedup=True, write_dedup=False
        )
        self.assertEqual(stats.skipped_dedup, 0)
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(record_file.read_text(encoding="utf-8"), before)

        with self.assertRaises(ValueError):
            time_window("2026-11-26 12:00:00", "2026-11-26 01:00:00", 168)
        with self.assertRaises(RuntimeError):
            time_window(0, 200 * 3600 * 1000, 168)

    def test_http_contract_and_lock(self) -> None:
        updated_ms = int(time.time() * 1000)
        sessions = [{"id": "ses_1", "time": {"created": 1, "updated": updated_ms}}]
        agent = FakeAgent(sessions, {"ses_1": make_archive("ses_1", "t", text="Traceback")})
        manage = FakeManage([{"id": "r12", "name": "异常", "pattern": "Traceback", "sandboxIds": ""}])
        runtime = self.build_runtime(agent, manage)
        runtime.cache.refresh()
        server = create_server(self.settings, runtime=runtime, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return response.status, json.loads(response.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            status, health = call("GET", "/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["returnCode"], "SUC0000")
            self.assertIsNone(health["errorMsg"])
            self.assertEqual(health["body"]["sandboxId"], "sb-1")
            self.assertEqual(health["body"]["userId"], "u-1")

            status, rules = call("GET", "/api/v1/rules")
            self.assertEqual(status, 200)
            self.assertEqual(rules["body"]["count"], 1)
            self.assertTrue(rules["body"]["rules"][0]["compiled"])

            status, result = call("POST", "/api/v1/scan", {"force": True})
            self.assertEqual(status, 200)
            self.assertEqual(result["body"]["sessionsHit"], 1)

            status, result = call(
                "POST",
                "/api/v1/backfill",
                {"startTime": "2026-11-26 00:00:00", "endTime": "2026-11-26 23:59:59"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(result["body"]["skippedDedup"], 0)

            status, result = call("POST", "/api/v1/backfill", {"startTime": "bad", "endTime": "x"})
            self.assertEqual(status, 400)
            self.assertEqual(result["returnCode"], "BEE0002")
            self.assertIsNotNone(result["errorMsg"])
            self.assertIsNone(result["body"])

            status, status_data = call("GET", "/api/v1/status")
            self.assertEqual(status, 200)
            self.assertEqual(status_data["body"]["lastKind"], "backfill")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_agent_error_maps_to_502(self) -> None:
        class FailingAgent(FakeAgent):
            def list_sessions_paged(self, **kwargs: Any):
                raise AgentApiError(
                    "agent 接口 GET /experimental/session 返回 401", status_code=401
                )

        runtime = self.build_runtime(FailingAgent([], {}), FakeManage())
        server = create_server(self.settings, runtime=runtime, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                base + "/api/v1/backfill",
                data=json.dumps(
                    {"startTime": "2026-11-26 00:00:00", "endTime": "2026-11-26 23:59:59"}
                ).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    status, payload = response.status, json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                status, payload = exc.code, json.loads(exc.read().decode("utf-8"))
            self.assertEqual(status, 502)
            self.assertEqual(payload["returnCode"], "BEE0006")
            self.assertIn("401", payload["errorMsg"])
            self.assertIsNone(payload["body"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_export_falls_back_on_non_json(self) -> None:
        calls: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                calls.append(parsed.path)
                if parsed.path.endswith("/export"):
                    body = b"<!doctype html><html></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path.endswith("/message"):
                    self._json([{"info": {"id": "msg_1", "role": "assistant"}, "parts": []}])
                    return
                self._json({"id": "ses_x", "title": "t"})

            def _json(self, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = AgentClient(
                Settings(
                    agent_base_url=f"http://127.0.0.1:{server.server_address[1]}",
                    agent_auth_bootstrap=False,
                    agent_auth_process_lookup=False,
                    agent_timeout_seconds=5,
                )
            )
            archive = client.export_session("ses_x")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(archive["info"]["id"], "ses_x")
        self.assertEqual([item["info"]["id"] for item in archive["messages"]], ["msg_1"])
        self.assertIn("/session/ses_x/export", calls)
        self.assertIn("/session/ses_x/message", calls)

    def test_agent_paging_and_fallback(self) -> None:
        class AgentHandler(BaseHTTPRequestHandler):
            experimental = True

            def log_message(self, *_: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                params = parse_qs(parsed.query)
                if parsed.path == "/testagent/server/auth":
                    self._json({"token": None})
                    return
                if parsed.path == "/experimental/session" and self.__class__.experimental:
                    if "cursor" not in params:
                        self._json(
                            [{"id": "a", "time": {"updated": 300}}, {"id": "b", "time": {"updated": 200}}],
                            {"x-next-cursor": "100"},
                        )
                    else:
                        self._json([{"id": "c", "time": {"updated": 50}}])
                    return
                if parsed.path == "/session":
                    self._json([{"id": "a", "time": {"updated": 300}}])
                    return
                self.send_error(404)

            def _json(self, payload: Any, headers: dict[str, str] | None = None) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), AgentHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client_settings = Settings(
            agent_base_url=f"http://127.0.0.1:{server.server_address[1]}",
            agent_auth_bootstrap=False,
            agent_timeout_seconds=5,
        )
        try:
            client = AgentClient(client_settings)
            sessions, paged = client.list_sessions_paged(since_ms=0, end_ms=1000, page_size=2)
            self.assertTrue(paged)
            self.assertEqual([item["id"] for item in sessions], ["a", "b", "c"])

            AgentHandler.experimental = False
            fallback, paged = client.list_sessions_paged(since_ms=0, end_ms=1000, page_size=2)
            self.assertFalse(paged)
            self.assertEqual([item["id"] for item in fallback], ["a"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class ConfigDefaultsTestCase(unittest.TestCase):
    """环境变量缺失时布尔配置必须回落到默认值。"""

    def test_missing_env_bool_uses_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(_env_bool("ABSENT_BOOL_KEY", default=True))
            self.assertFalse(_env_bool("ABSENT_BOOL_KEY", default=False))

    def test_from_env_keeps_auth_defaults(self) -> None:
        env = {
            "TESTAGENT_CLOUD_SERVICE_ID": "sb",
            "TESTAGENT_CLOUD_SERVICE_USER": "u",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env(dotenv=None)
        self.assertTrue(settings.agent_auth_bootstrap)
        self.assertTrue(settings.agent_auth_process_lookup)
        self.assertTrue(settings.dedup_by_updated)
        self.assertFalse(settings.scan_on_start)


class AgentAuthTestCase(unittest.TestCase):
    """自举接口失效时，进程环境变量兜底的鉴权链路。"""

    def setUp(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.valid_token = base64.b64encode(b"opencode:secret").decode("ascii")

    def _start_server(self, *, bootstrap_status: int = 401, bootstrap_token: str | None = None):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                auth = self.headers.get("Authorization", "")
                outer.requests.append({"path": parsed.path, "authorization": auth})
                if parsed.path == "/testagent/server/auth":
                    if bootstrap_status != 200:
                        self.send_error(bootstrap_status)
                        return
                    self._json({"token": bootstrap_token})
                    return
                if parsed.path == "/experimental/session":
                    if auth != "Basic " + outer.valid_token:
                        self.send_error(401)
                        return
                    self._json([{"id": "ses_ok", "time": {"updated": 1}}])
                    return
                self.send_error(404)

            def _json(self, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _client(self, base_url: str, **overrides: Any) -> AgentClient:
        return AgentClient(
            Settings(
                agent_base_url=base_url,
                agent_timeout_seconds=5,
                agent_retries=1,
                **overrides,
            )
        )

    def _session_auths(self) -> list[str]:
        return [item["authorization"] for item in self.requests if item["path"] == "/experimental/session"]

    def test_bootstrap_401_falls_back_to_process_env(self) -> None:
        base_url = self._start_server()
        with mock.patch("agent.find_server_credentials", return_value="Basic " + self.valid_token) as finder:
            client = self._client(base_url)
            sessions, paged = client.list_sessions_paged(since_ms=0, end_ms=1000)

        self.assertTrue(paged)
        self.assertEqual([item["id"] for item in sessions], ["ses_ok"])
        finder.assert_called_once_with(base_url)
        self.assertEqual(self._session_auths(), ["Basic " + self.valid_token])

    def test_bootstrap_401_without_fallback_raises_actionable_error(self) -> None:
        base_url = self._start_server()
        with mock.patch("agent.find_server_credentials", return_value=None):
            client = self._client(base_url)
            with self.assertRaises(AgentApiError) as ctx:
                client.list_sessions_paged(since_ms=0, end_ms=1000)

        self.assertIn("AGENT_PASSWORD", str(ctx.exception))
        self.assertEqual(self._session_auths(), [])

    def test_fallback_can_be_disabled(self) -> None:
        base_url = self._start_server()
        with mock.patch("agent.find_server_credentials") as finder:
            client = self._client(base_url, agent_auth_process_lookup=False)
            with self.assertRaises(AgentApiError):
                client.list_sessions_paged(since_ms=0, end_ms=1000)
        finder.assert_not_called()

    def test_401_refreshes_credentials_and_retries(self) -> None:
        base_url = self._start_server(bootstrap_status=200, bootstrap_token="wrong")
        with mock.patch("agent.find_server_credentials", return_value="Basic " + self.valid_token) as finder:
            client = self._client(base_url)
            sessions, _ = client.list_sessions_paged(since_ms=0, end_ms=1000)

        self.assertEqual([item["id"] for item in sessions], ["ses_ok"])
        self.assertEqual(self._session_auths(), ["Basic wrong", "Basic " + self.valid_token])
        finder.assert_called_once_with(base_url)


class RuleRunTestCase(unittest.TestCase):
    """立即执行请求与规则长轮询用例（复用采集测试夹具，避免重复执行父类用例）。"""

    setUp = CollectionTestCase.setUp
    tearDown = CollectionTestCase.tearDown
    build_runtime = CollectionTestCase.build_runtime

    def test_rule_run_request_triggers_scan_and_ack(self) -> None:
        updated_ms = int(time.time() * 1000)
        agent = FakeAgent(
            [{"id": "ses_1", "time": {"created": 1, "updated": updated_ms}}],
            {"ses_1": make_archive("ses_1", "t", text="Traceback")},
        )
        manage = FakeManage(
            [
                {
                    "id": "r12",
                    "name": "异常",
                    "pattern": "Traceback",
                    "runRequestedTime": "2026-12-06 12:00:00.000123",
                },
                {
                    "id": "r13",
                    "name": "其他沙箱",
                    "pattern": "x",
                    "sandboxIds": "sb-2",
                    "runRequestedTime": "2026-12-06 12:00:00.000124",
                },
            ]
        )
        runtime = self.build_runtime(agent, manage)
        runtime.cache.refresh()
        self.assertEqual(runtime.cache.pending_runs(), [("r12", "2026-12-06 12:00:00.000123")])

        runtime._requested_scan()

        self.assertEqual(runtime.cache.pending_runs(), [])
        self.assertEqual(len(manage.acked), 1)
        ack = manage.acked[0]
        self.assertEqual(ack["rule_id"], "r12")
        self.assertEqual(ack["sandbox_id"], "sb-1")
        self.assertEqual(ack["status"], "done")
        self.assertEqual(ack["stats"]["sessionsHit"], 1)
        self.assertEqual(len(manage.stored), 1)

        runtime.cache.refresh()
        self.assertEqual(runtime.cache.pending_runs(), [])
        again = RuleCache(self.settings, manage)
        again.refresh()
        self.assertEqual(again.pending_runs(), [])

    def test_manual_scan_refreshes_rules(self) -> None:
        updated_ms = int(time.time() * 1000)
        agent = FakeAgent(
            [{"id": "ses_1", "time": {"created": 1, "updated": updated_ms}}],
            {"ses_1": make_archive("ses_1", "t", text="Traceback")},
        )
        manage = FakeManage([{"id": "r12", "name": "异常", "pattern": "Traceback"}])
        runtime = self.build_runtime(agent, manage)
        self.assertEqual(runtime.cache.snapshot(), ())
        server = create_server(self.settings, runtime=runtime, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                base + "/api/v1/scan",
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(payload["returnCode"], "SUC0000")
        self.assertEqual(payload["body"]["sessionsHit"], 1)

    def test_manage_client_long_poll_params(self) -> None:
        seen: dict[str, str] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                seen["path"] = self.path
                body = json.dumps(
                    {
                        "returnCode": "SUC0000",
                        "errorMsg": None,
                        "body": {"total": 0, "version": "v9", "rules": []},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            settings = Settings(
                sandbox_id="sb-1",
                user_id="u-1",
                state_dir=Path(self.tmp.name),
                manage_base_url=f"http://127.0.0.1:{server.server_address[1]}",
            )
            client = ManageClient(settings)
            rules, version, scans = client.get_rules_versioned(wait=3, version="v1")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(rules, [])
        self.assertEqual(version, "v9")
        self.assertEqual(scans, [])
        self.assertIn("enabledOnly=true", seen["path"])
        self.assertIn("wait=3", seen["path"])
        self.assertIn("version=v1", seen["path"])


def ok_msg(mid: str, pid: str = "prt_tool", shot: str | None = "snap") -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if shot:
        parts.append({"id": "prt_start", "type": "step-start", "snapshot": shot})
    parts.append({"id": pid, "type": "tool", "state": {"status": "completed", "output": "ok"}})
    return {"info": {"id": mid, "role": "assistant"}, "parts": parts}


class SessionScanTestCase(unittest.TestCase):
    setUp = CollectionTestCase.setUp
    tearDown = CollectionTestCase.tearDown
    build_runtime = CollectionTestCase.build_runtime

    def test_tool_messages_filters_and_caps(self) -> None:
        archive = {
            "info": {"id": "ses_1", "title": "t", "directory": "/app/biaobai"},
            "messages": [
                {"info": {"id": "msg_user", "role": "user"}, "parts": [{"type": "text", "text": "hi"}]},
                ok_msg("msg_ok"),
                {
                    "info": {"id": "msg_err", "role": "assistant"},
                    "parts": [{"id": "prt_err", "type": "tool", "state": {"status": "error"}}],
                },
                {
                    "info": {"id": "msg_failed", "role": "assistant"},
                    "parts": [{"id": "prt_fail", "type": "tool", "state": {"status": "completed", "error": "boom"}}],
                },
                {
                    "info": {"id": "msg_mixed", "role": "assistant"},
                    "parts": [
                        {"id": "prt_a", "type": "tool", "state": {"status": "completed"}},
                        {"id": "prt_b", "type": "tool", "state": {"status": "running"}},
                    ],
                },
                {
                    "info": {"id": "msg_text", "role": "assistant"},
                    "parts": [{"id": "prt_text", "type": "text", "text": "no tools"}],
                },
            ],
        }
        rows = tool_messages(archive)
        self.assertEqual([row["messageId"] for row in rows], ["msg_ok"])
        self.assertEqual(rows[0]["snapshot"], "snap")
        self.assertEqual(rows[0]["partId"], "prt_tool")
        self.assertEqual(rows[0]["directory"], "/app/biaobai")

        many = {
            "info": {"id": "ses_2"},
            "messages": [ok_msg(f"msg_{index}", pid=f"prt_{index}", shot=None) for index in range(120)],
        }
        capped = tool_messages(many)
        self.assertEqual(len(capped), SCAN_LIMIT)
        self.assertEqual(capped[0]["messageId"], "msg_0")
        self.assertEqual(capped[-1]["messageId"], "msg_99")

    def test_run_session_stores_active_collection(self) -> None:
        agent = FakeAgent([], {"ses_1": {"info": {"id": "ses_1", "title": "回放"}, "messages": [ok_msg("msg_ok")]}})
        manage = FakeManage()
        runtime = self.build_runtime(agent, manage)
        result = runtime.scanner.run_session("ses_1")
        self.assertEqual(result["messages"], 1)
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(result["collectionId"], "col-1")
        self.assertEqual(len(manage.stored), 1)
        row = manage.stored[0]
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["ruleIds"], ["session-tools"])
        coords = row["matchCoords"][0]["coords"]
        self.assertEqual(coords[0]["messageId"], "msg_ok")
        self.assertEqual(coords[0]["snapshot"], "snap")

    def test_session_scan_request_acks_and_dedups(self) -> None:
        agent = FakeAgent([], {"ses_1": {"info": {"id": "ses_1", "title": "t"}, "messages": [ok_msg("msg_ok")]}})
        manage = FakeManage()
        manage.scans = [
            {
                "id": "scan1",
                "sandboxId": "sb-1",
                "sessionId": "ses_1",
                "requestedTime": "2026-12-06 12:00:00.000001",
            }
        ]
        runtime = self.build_runtime(agent, manage)
        runtime.cache.refresh()
        self.assertEqual(len(runtime.cache.pending_scans()), 1)

        runtime._requested_session()

        self.assertEqual(runtime.cache.pending_scans(), [])
        self.assertEqual(runtime.last_kind, "session")
        self.assertEqual(len(manage.acked_scans), 1)
        ack = manage.acked_scans[0]
        self.assertEqual(ack["scan_id"], "scan1")
        self.assertEqual(ack["sandbox_id"], "sb-1")
        self.assertEqual(ack["status"], "done")
        self.assertEqual(ack["stats"]["messages"], 1)
        self.assertEqual(ack["collection_id"], "col-1")
        self.assertEqual(manage.stored[0]["status"], "active")

        runtime.cache.refresh()
        self.assertEqual(runtime.cache.pending_scans(), [])
        again = RuleCache(self.settings, manage)
        again.refresh()
        self.assertEqual(again.pending_scans(), [])

    def test_session_scan_ignores_other_sandbox(self) -> None:
        manage = FakeManage()
        manage.scans = [
            {
                "id": "scan2",
                "sandboxId": "sb-2",
                "sessionId": "ses_x",
                "requestedTime": "2026-12-06 12:00:00.000002",
            }
        ]
        runtime = self.build_runtime(FakeAgent([], {}), manage)
        runtime.cache.refresh()
        self.assertEqual(runtime.cache.pending_scans(), [])

    def test_session_scan_no_tools_acks_zero(self) -> None:
        agent = FakeAgent(
            [],
            {
                "ses_empty": {
                    "info": {"id": "ses_empty", "title": "empty"},
                    "messages": [{"info": {"id": "msg_text", "role": "assistant"}, "parts": [{"type": "text", "text": "hi"}]}],
                }
            },
        )
        manage = FakeManage()
        manage.scans = [
            {
                "id": "scan3",
                "sandboxId": "sb-1",
                "sessionId": "ses_empty",
                "requestedTime": "2026-12-06 12:00:00.000003",
            }
        ]
        runtime = self.build_runtime(agent, manage)
        runtime.cache.refresh()
        runtime._requested_session()
        self.assertEqual(manage.stored, [])
        self.assertEqual(manage.acked_scans[0]["status"], "done")
        self.assertEqual(manage.acked_scans[0]["stats"]["messages"], 0)
        self.assertEqual(manage.acked_scans[0]["collection_id"], "")
        self.assertEqual(runtime.cache.pending_scans(), [])

    def test_session_row_keeps_directory(self) -> None:
        archive = {"info": {"id": "ses_1", "title": "回放", "directory": "/app/biaobai"}, "messages": []}
        row = session_row(archive, [{"messageId": "msg_ok"}], "2026-12-06 12:00:00")
        assert row is not None
        self.assertEqual(row["directory"], "/app/biaobai")


if __name__ == "__main__":
    unittest.main()

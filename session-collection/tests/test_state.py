"""状态存储测试（去重签名 + 水位线 + 过期清理）。"""

from __future__ import annotations

import asyncio
import json
import time

from app.state import StateStore


def test_should_report_for_new_and_changed_signature(tmp_path):
    store = StateStore(tmp_path / "state.json")

    assert store.should_report("ses_1", "sig-a") is True
    store.mark_reported(session_id="ses_1", signature="sig-a", match_types=["abnormal"])
    assert store.should_report("ses_1", "sig-a") is False
    assert store.should_report("ses_1", "sig-b") is True


def test_watermark_uses_lookback_before_first_scan(tmp_path):
    store = StateStore(tmp_path / "state.json")
    now = int(time.time() * 1000)
    watermark = store.watermark_ms(lookback_hours=2, overlap_seconds=0)
    assert abs(watermark - (now - 2 * 3600 * 1000)) < 5_000


def test_watermark_follows_last_successful_scan(tmp_path):
    store = StateStore(tmp_path / "state.json")
    finished = int(time.time() * 1000) - 60_000
    store.mark_scan(started_at=finished - 5_000, finished_at=finished, window_start=finished - 3_600_000, processed_updated=finished)

    watermark = store.watermark_ms(lookback_hours=24, overlap_seconds=120)
    assert watermark == finished - 120_000


def test_failed_scan_does_not_advance_watermark(tmp_path):
    store = StateStore(tmp_path / "state.json")
    finished = int(time.time() * 1000) - 60_000
    store.mark_scan(started_at=finished, finished_at=finished, window_start=finished, processed_updated=finished)
    store.mark_scan(started_at=finished + 1_000, finished_at=None, window_start=None)

    assert store.watermark_ms(lookback_hours=24, overlap_seconds=0) == finished


def test_watermark_clamped_to_day_start(tmp_path):
    """只扫当天：上次扫描完成在昨天，下界也要钳到今天 00:00。"""

    from app.timeutil import local_day_start_ms

    store = StateStore(tmp_path / "state.json")
    yesterday = int(time.time() * 1000) - 26 * 3600 * 1000
    store.mark_scan(started_at=yesterday, finished_at=yesterday, window_start=None, processed_updated=yesterday)

    day_start = local_day_start_ms(int(time.time() * 1000))
    watermark = store.watermark_ms(lookback_hours=24, overlap_seconds=120, day_start_ms=day_start)
    assert watermark == day_start


def test_watermark_not_clamped_when_later_than_day_start(tmp_path):
    from app.timeutil import local_day_start_ms

    store = StateStore(tmp_path / "state.json")
    finished = int(time.time() * 1000) - 60_000
    store.mark_scan(started_at=finished, finished_at=finished, window_start=None, processed_updated=finished)

    day_start = local_day_start_ms(int(time.time() * 1000))
    watermark = store.watermark_ms(lookback_hours=24, overlap_seconds=0, day_start_ms=day_start)
    assert watermark == finished
    assert watermark > day_start


def test_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "nested" / "state.json"
    store = StateStore(path)
    store.mark_reported(session_id="ses_9", signature="sig-9", match_types=["completed"])
    store.mark_scan(started_at=1_000, finished_at=2_000, window_start=500, processed_updated=1_800)
    asyncio.run(store.save())

    reloaded = StateStore(path)
    asyncio.run(reloaded.load())
    assert reloaded.should_report("ses_9", "sig-9") is False
    assert reloaded.snapshot()["lastScanFinishedAt"] == 2_000
    assert reloaded.snapshot()["lastProcessedUpdated"] == 1_800

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1


def test_load_corrupted_file_falls_back_to_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    store = StateStore(path)
    asyncio.run(store.load())
    assert store.reported_count() == 0


def test_prune_removes_old_entries(tmp_path):
    store = StateStore(tmp_path / "state.json")
    now = int(time.time() * 1000)
    store.mark_reported(session_id="old", signature="s", match_types=[], reported_at=now - 40 * 24 * 3600 * 1000)
    store.mark_reported(session_id="fresh", signature="s", match_types=[], reported_at=now)

    removed = store.prune(now_ms=now, retention_days=30)
    assert removed == 1
    assert store.should_report("old", "s") is True
    assert store.should_report("fresh", "s") is False

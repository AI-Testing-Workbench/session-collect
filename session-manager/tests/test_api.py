"""接口测试：用内存 FakeDB 注入 create_app，不打真实 TDSQL。"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.db import DatabaseError


class FakeDB:
    """与 Database 同接口的内存实现。"""

    def __init__(self, *, available: bool = True) -> None:
        self.available_flag = available
        self.last_error = None if available else "TDSQL 不可用（测试模拟）"
        self._rules: list[dict[str, Any]] = []
        self._next_rule_id = 1
        self._collections: list[dict[str, Any]] = []
        self._next_coll_id = 1

    def initialize(self) -> bool:
        return self.available_flag

    def available(self) -> bool:
        return self.available_flag

    # ---------------- rule ---------------- #
    def insert_rule(self, *, name, category, pattern, severity, description, enabled):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        if any(r["name"] == name for r in self._rules):
            raise DatabaseError(f"规则名已存在: {name}")
        rule = {
            "id": self._next_rule_id,
            "name": name,
            "category": category,
            "pattern": pattern,
            "severity": severity,
            "description": description,
            "enabled": enabled,
            "createdAt": "2026-11-19 10:00:00",
            "updatedAt": "2026-11-19 10:00:00",
        }
        self._next_rule_id += 1
        self._rules.append(rule)
        return dict(rule)

    def list_rules(self, *, enabled_only: bool = False):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        rows = [dict(r) for r in self._rules if (r["enabled"] or not enabled_only)]
        return rows

    def get_rule(self, *, rule_id=None, name=None):
        if rule_id is not None:
            found = [r for r in self._rules if r["id"] == rule_id]
        elif name is not None:
            found = [r for r in self._rules if r["name"] == name]
        else:
            found = []
        return dict(found[0]) if found else None

    def update_rule(self, rule_id: int, *, name=None, category=None, pattern=None,
                    severity=None, description=None, enabled=None):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        found = next((r for r in self._rules if r["id"] == rule_id), None)
        if found is None:
            return None
        if name is not None:
            name = name.strip()
            if any(r["name"] == name and r["id"] != rule_id for r in self._rules):
                raise DatabaseError(f"规则名已存在: {name}")
            found["name"] = name
        for key, value in (("category", category), ("pattern", pattern),
                           ("severity", severity), ("description", description)):
            if value is not None:
                found[key] = value
        if enabled is not None:
            found["enabled"] = enabled
        return dict(found)

    def delete_rule(self, rule_id: int):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        before = len(self._rules)
        self._rules = [r for r in self._rules if r["id"] != rule_id]
        return len(self._rules) < before

    # ---------------- session_collection ---------------- #
    def upsert_collections(self, rows):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        affected = 0
        for row in rows:
            key = (row["sandbox_id"], row["session_id"])
            for existing in self._collections:
                if (existing["sandbox_id"], existing["session_id"]) == key:
                    existing.update({k: v for k, v in row.items() if k not in ("id",)})
                    affected += 1
                    break
            else:
                # 模拟 DB 的 collected_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                stored = {k: v for k, v in row.items()}
                if not stored.get("collected_at"):
                    stored["collected_at"] = datetime.now()
                self._collections.append(
                    {
                        "id": self._next_coll_id,
                        **stored,
                    }
                )
                self._next_coll_id += 1
                affected += 1
        return affected

    def query_collections(self, *, start, end, sandbox_id, state, session_id, limit, offset):
        if not self.available_flag:
            raise DatabaseError("TDSQL 不可用")
        rows = []
        for row in self._collections:
            collected = row.get("collected_at")
            if start and collected and collected < start:
                continue
            if end and collected and collected >= end:
                continue
            if sandbox_id and row.get("sandbox_id") != sandbox_id:
                continue
            if state and row.get("state") != state:
                continue
            if session_id and row.get("session_id") != session_id:
                continue
            rows.append(row)
        rows.sort(key=lambda r: (r.get("collected_at") or datetime.min, r["id"]), reverse=True)
        return [self._out(r) for r in rows[offset : offset + limit]]

    @staticmethod
    def _out(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "scanId": row.get("scan_id"),
            "sandboxId": row.get("sandbox_id"),
            "sessionId": row.get("session_id"),
            "title": row.get("title"),
            "state": row.get("state"),
            "matchTypes": (row.get("match_types") or "").split(",") if row.get("match_types") else [],
            "toolCalls": row.get("tool_calls"),
            "toolErrors": row.get("tool_errors"),
            "toolErrorRate": row.get("tool_error_rate"),
            "errorCount": row.get("error_count"),
            "retryCount": row.get("retry_count"),
            "metricHits": json.loads(row["metric_hits"]) if row.get("metric_hits") else [],
            "stateHits": json.loads(row["state_hits"]) if row.get("state_hits") else [],
            "collectedAt": row["collected_at"].isoformat(sep=" ", timespec="seconds") if row.get("collected_at") else None,
        }


def build_client(tmp_path, db: FakeDB | None = None) -> TestClient:
    settings = Settings(
        service_port=8090,
        ingest_token="",
    )
    app = create_app(settings, database=db or FakeDB())
    return TestClient(app)


# ------------------------------ 规则三接口 ------------------------------ #
def test_rule_crud_flow(tmp_path):
    with build_client(tmp_path) as client:
        # 1) 添加
        created = client.post(
            "/api/v1/rules",
            json={
                "name": "python_traceback",
                "category": "abnormal",
                "pattern": r"Traceback \(most recent call last\)",
                "severity": "error",
                "description": "Python 堆栈",
            },
        )
        assert created.status_code == 201
        rule = created.json()["rule"]
        assert rule["id"] == 1 and rule["enabled"] is True

        # 2) 读取
        listed = client.get("/api/v1/rules")
        assert listed.status_code == 200
        assert listed.json()["count"] == 1

        # 2b) enabledOnly
        client.post(
            "/api/v1/rules",
            json={"name": "disabled_rule", "category": "abnormal", "pattern": "xyz", "enabled": False},
        )
        assert client.get("/api/v1/rules?enabledOnly=true").json()["count"] == 1
        assert client.get("/api/v1/rules").json()["count"] == 2

        # 3) 删除（按 id）
        deleted = client.delete("/api/v1/rules/1")
        assert deleted.status_code == 200 and deleted.json()["deleted"] == 1
        assert client.delete("/api/v1/rules/1").status_code == 404

        # 3b) 删除（按 name）
        deleted = client.delete("/api/v1/rules?name=disabled_rule")
        assert deleted.status_code == 200


def test_rule_validation(tmp_path):
    with build_client(tmp_path) as client:
        # 非法正则 → 422
        bad = client.post("/api/v1/rules", json={"name": "bad", "pattern": "([unclosed"})
        assert bad.status_code == 422
        assert "非法正则" in bad.text

        # 重名 → 409
        client.post("/api/v1/rules", json={"name": "dup", "pattern": "abc"})
        dup = client.post("/api/v1/rules", json={"name": "dup", "pattern": "abc"})
        assert dup.status_code == 409


def test_rule_update_and_toggle(tmp_path):
    with build_client(tmp_path) as client:
        created = client.post(
            "/api/v1/rules",
            json={"name": "editable", "category": "abnormal", "pattern": r"Traceback \(most recent call last\)"},
        )
        rule_id = created.json()["rule"]["id"]

        # 1) 部分编辑：只改正则
        updated = client.put(f"/api/v1/rules/{rule_id}", json={"pattern": r"\bpanic:\s"})
        assert updated.status_code == 200
        rule = updated.json()["rule"]
        assert rule["pattern"] == r"\bpanic:\s"
        assert rule["name"] == "editable" and rule["category"] == "abnormal" and rule["enabled"] is True

        # 2) 停用（enabled=false）→ enabledOnly 列表不再包含
        toggled = client.put(f"/api/v1/rules/{rule_id}", json={"enabled": False})
        assert toggled.status_code == 200 and toggled.json()["rule"]["enabled"] is False
        assert client.get("/api/v1/rules?enabledOnly=true").json()["count"] == 0
        assert client.get("/api/v1/rules").json()["count"] == 1

        # 3) 重新启用
        assert client.put(f"/api/v1/rules/{rule_id}", json={"enabled": True}).json()["rule"]["enabled"] is True

        # 4) 重名 → 409；不存在的 id → 404；非法正则 → 422
        client.post("/api/v1/rules", json={"name": "other", "pattern": "abc"})
        assert client.put(f"/api/v1/rules/{rule_id}", json={"name": "other"}).status_code == 409
        assert client.put("/api/v1/rules/999", json={"enabled": False}).status_code == 404
        assert client.put(f"/api/v1/rules/{rule_id}", json={"pattern": "([unclosed"}).status_code == 422

        # 5) 类别切换为 threshold 后，pattern 必须是阈值表达式
        bad_switch = client.put(f"/api/v1/rules/{rule_id}", json={"category": "threshold"})
        assert bad_switch.status_code == 422
        good_switch = client.put(
            f"/api/v1/rules/{rule_id}",
            json={"category": "threshold", "pattern": "tool_error_rate>=0.2"},
        )
        assert good_switch.status_code == 200
        assert good_switch.json()["rule"]["category"] == "threshold"
        assert good_switch.json()["rule"]["pattern"] == "tool_error_rate>=0.2"


def test_threshold_rule_validation(tmp_path):
    with build_client(tmp_path) as client:
        # 合法阈值规则
        ok = client.post(
            "/api/v1/rules",
            json={"name": "工具错误率≥10%", "category": "threshold", "pattern": "tool_error_rate>=0.1"},
        )
        assert ok.status_code == 201
        assert ok.json()["rule"]["pattern"] == "tool_error_rate>=0.1"

        # 其它指标 + 运算符 + 空格规范化
        other = client.post(
            "/api/v1/rules",
            json={"name": "工具错误数>2", "category": "threshold", "pattern": " tool_errors > 2 "},
        )
        assert other.status_code == 201
        assert other.json()["rule"]["pattern"] == "tool_errors>2"

        # 未知指标 → 422
        unknown = client.post(
            "/api/v1/rules",
            json={"name": "bad_metric", "category": "threshold", "pattern": "unknown_metric>=1"},
        )
        assert unknown.status_code == 422

        # 非法表达式 / 超范围阈值 → 422
        bad_fmt = client.post(
            "/api/v1/rules",
            json={"name": "bad_fmt", "category": "threshold", "pattern": "rate>0.5"},
        )
        assert bad_fmt.status_code == 422
        bad_range = client.post(
            "/api/v1/rules",
            json={"name": "bad_range", "category": "threshold", "pattern": "tool_error_rate>=1.5"},
        )
        assert bad_range.status_code == 422
        bad_regex = client.post(
            "/api/v1/rules",
            json={"name": "bad_regex", "category": "abnormal", "pattern": "([unclosed"},
        )
        assert bad_regex.status_code == 422


# ---------------------------- 采集数据接口 ---------------------------- #
def _session_payload(session_id: str, sandbox_id: str = "sbx-001") -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "sandboxId": sandbox_id,
        "title": "测试会话",
        "state": "completed",
        "stateHits": [{"rule": "正常执行完成的数据", "state": "completed", "severity": "info"}],
        "matchTypes": ["session_state"],
        "toolCalls": 5,
        "toolErrors": 1,
        "toolErrorRate": 0.2,
        "errorCount": 0,
        "retryCount": 0,
        "updatedAt": int(time.time() * 1000) - 60_000,
        "abnormalHits": [],
        "metricHits": [
            {
                "rule": "工具错误率≥5%",
                "metric": "tool_error_rate",
                "operator": ">=",
                "threshold": 0.05,
                "value": 0.2,
                "severity": "error",
            }
        ],
    }


def test_ingest_and_time_range_query(tmp_path):
    now = int(time.time() * 1000)
    t1 = now - 3_600_000  # ses_a/ses_b 的采集时间（1 小时前）
    with build_client(tmp_path) as client:
        # 批量写入
        ingested = client.post(
            "/api/v1/collections",
            json={
                "scanId": "scn_1",
                "sandboxId": "sbx-001",
                "collectedAt": t1,
                "sessions": [_session_payload("ses_a"), _session_payload("ses_b")],
            },
        )
        assert ingested.status_code == 200
        assert ingested.json() == {"accepted": 2, "affected": 2}

        # 另一沙箱的一条会话
        others = client.post(
            "/api/v1/collections",
            json={"sessions": [_session_payload("ses_c", sandbox_id="sbx-002")]},
        )
        assert others.status_code == 200
        assert others.json()["accepted"] == 1

        # 缺 sandboxId → 400
        missing = client.post("/api/v1/collections", json={"sessions": [{"sessionId": "ses_x"}]})
        assert missing.status_code == 400

        # 按时间段查询（毫秒）：只覆盖 1 小时前那一批
        query = client.get(f"/api/v1/collections?startTime={t1 - 60_000}&endTime={t1 + 60_000}")
        assert query.status_code == 200
        body = query.json()
        assert body["count"] == 2  # ses_a / ses_b（ses_c 不在时间窗内）
        assert {c["sessionId"] for c in body["collections"]} == {"ses_a", "ses_b"}
        assert body["collections"][0]["matchTypes"] == ["session_state"]
        assert body["collections"][0]["stateHits"][0]["state"] == "completed"
        assert body["collections"][0]["metricHits"][0]["rule"] == "工具错误率≥5%"
        assert body["collections"][0]["metricHits"][0]["value"] == 0.2

        # 日期字符串 + 过滤：当天全量窗口里按沙箱过滤
        by_date = client.get(f"/api/v1/collections?startTime={now - 86_400_000}&endTime={now + 3_600_000}&sandboxId=sbx-002")
        assert by_date.json()["count"] == 1
        assert by_date.json()["collections"][0]["sessionId"] == "ses_c"

        # 状态过滤
        by_state = client.get(f"/api/v1/collections?startTime={now - 86_400_000}&endTime={now + 3_600_000}&state=completed")
        assert by_state.json()["count"] == 3

        # upsert：同一 session 再次写入是更新而不是新增
        again = client.post(
            "/api/v1/collections",
            json={"scanId": "scn_2", "sandboxId": "sbx-001", "sessions": [_session_payload("ses_a")]},
        )
        assert again.json()["accepted"] == 1
        total = client.get(f"/api/v1/collections?startTime={now - 86_400_000}&endTime={now + 3_600_000}")
        assert total.json()["count"] == 3


def test_ingest_token_enforced(tmp_path):
    settings = Settings(
        service_port=8090,
        ingest_token="s3cret",
    )
    with TestClient(create_app(settings, database=FakeDB())) as client:
        denied = client.post("/api/v1/collections", json=_session_payload("ses_1"))
        assert denied.status_code == 401

        allowed = client.post(
            "/api/v1/collections",
            json=_session_payload("ses_1"),
            headers={"Authorization": "Bearer s3cret"},
        )
        assert allowed.status_code == 200


def test_db_unavailable_returns_503(tmp_path):
    with build_client(tmp_path, db=FakeDB(available=False)) as client:
        assert client.get("/health").json()["status"] == "degraded"
        assert client.get("/api/v1/rules").status_code == 503
        assert client.post("/api/v1/rules", json={"name": "x", "pattern": "y"}).status_code == 503
        assert client.delete("/api/v1/rules/1").status_code == 503
        assert client.get("/api/v1/collections").status_code == 503


def test_index_page_served(tmp_path):
    with build_client(tmp_path) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "采集规则配置" in page.text

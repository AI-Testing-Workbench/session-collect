"""SQLite 后端专项测试：不依赖任何外部数据库。"""

from __future__ import annotations

from pathlib import Path

from app.config import Settings
from app.db import Database, DatabaseError


def _sqlite_settings(tmp_path: Path) -> Settings:
    s = Settings.from_env(dotenv=None)
    s.db_type = "sqlite"
    s.sqlite_path = str(tmp_path / "db" / "test.sqlite3")
    return s


def test_sqlite_initialize_creates_db_and_tables(tmp_path):
    s = _sqlite_settings(tmp_path)
    db = Database(s)

    assert db.initialize() is True
    assert (tmp_path / "db" / "test.sqlite3").exists()

    # 三条默认规则已写入
    rules = db.list_rules()
    names = [r["name"] for r in rules]
    assert "异常数据" in names
    assert "正常执行完成的数据" in names
    assert "工具错误率≥5%" in names
    assert all(r["enabled"] for r in rules if r["name"] == "异常数据")
    assert rules[0]["category"] == "abnormal"


def test_sqlite_seed_is_idempotent(tmp_path):
    db = Database(_sqlite_settings(tmp_path))
    assert db.initialize() is True
    assert db.seed_default_rules() == 0  # 再次种子不重复


def test_sqlite_rule_crud_and_toggle(tmp_path):
    db = Database(_sqlite_settings(tmp_path))
    db.initialize()

    created = db.insert_rule(
        name="自定义规则",
        category="abnormal",
        pattern=r"\bBADWORD\b",
        severity="warning",
        description=None,
        enabled=True,
    )
    assert created["id"] > 0
    assert created["enabled"] is True
    assert created["createdAt"]  # 时间字段已格式化为字符串

    # 重名 → 友好冲突错误
    try:
        db.insert_rule(
            name="自定义规则", category="abnormal", pattern="x", severity="error", description=None, enabled=True
        )
        raise AssertionError("应当抛出重名冲突")
    except DatabaseError as exc:
        assert "规则名已存在" in str(exc)

    # 编辑 + 停用
    updated = db.update_rule(created["id"], enabled=False, description="已停用")
    assert updated is not None
    assert updated["enabled"] is False
    assert updated["description"] == "已停用"
    assert updated["updatedAt"]  # 触发器刷新了 updated_at

    # enabledOnly 过滤
    assert db.get_rule(rule_id=created["id"])["enabled"] is False
    enabled_names = [r["name"] for r in db.list_rules(enabled_only=True)]
    assert "自定义规则" not in enabled_names

    # 删除
    assert db.delete_rule(created["id"]) is True
    assert db.get_rule(rule_id=created["id"]) is None


def test_sqlite_upsert_and_time_query(tmp_path):
    from datetime import datetime, timedelta

    db = Database(_sqlite_settings(tmp_path))
    db.initialize()

    base = {
        "scan_id": "scan-1",
        "sandbox_id": "sbx-1",
        "title": "t",
        "status": "completed",
        "match_types": "abnormal",
        "tool_calls": 10,
        "tool_errors": 2,
        "tool_error_rate": 0.2,
        "error_count": 1,
        "retry_count": 0,
        "session_updated_at": 1700000000000,
        "detail": {"hits": [{"severity": "error"}]},
    }
    row1 = {**base, "session_id": "ses_a", "collected_at": datetime.now() - timedelta(hours=2)}
    row2 = {**base, "session_id": "ses_b", "collected_at": datetime.now()}

    assert db.upsert_collections([row1, row2]) >= 2

    # 同 (sandbox, session) 再写一次 → upsert 更新而非新增
    row1b = {**row1, "status": "failed", "tool_errors": 5, "detail": {"hits": []}}
    db.upsert_collections([row1b])

    rows = db.query_collections(
        start=None, end=None, sandbox_id="sbx-1", status=None, session_id=None, limit=10, offset=0
    )
    assert len(rows) == 2
    by_sid = {r["sessionId"]: r for r in rows}
    assert by_sid["ses_a"]["status"] == "failed"
    assert by_sid["ses_a"]["toolErrors"] == 5
    assert by_sid["ses_a"]["detail"] == {"hits": []}
    assert by_sid["ses_a"]["matchTypes"] == ["abnormal"]
    assert by_sid["ses_a"]["collectedAt"]

    # 时间段过滤：只取最近 1 小时 → 只有 ses_b
    recent = db.query_collections(
        start=datetime.now() - timedelta(hours=1),
        end=None,
        sandbox_id=None,
        status=None,
        session_id=None,
        limit=10,
        offset=0,
    )
    assert [r["sessionId"] for r in recent] == ["ses_b"]

    # status 过滤
    failed = db.query_collections(
        start=None, end=None, sandbox_id=None, status="failed", session_id=None, limit=10, offset=0
    )
    assert [r["sessionId"] for r in failed] == ["ses_a"]


def test_sqlite_fallback_when_mysql_unreachable(tmp_path):
    """模拟场景：TDSQL/MySQL 连不上时切到 SQLite 可正常工作。"""
    s = Settings.from_env(dotenv=None)
    s.db_type = "mysql"
    s.mysql_host = "127.0.0.1"
    s.mysql_port = 33990  # 不存在的端口
    s.mysql_connect_timeout = 1
    broken = Database(s)
    assert broken.initialize() is False  # MySQL 不可用

    s.db_type = "sqlite"
    s.sqlite_path = str(tmp_path / "fallback.sqlite3")
    ok = Database(s)
    assert ok.initialize() is True
    assert ok.list_rules()  # 规则可读、接口可用

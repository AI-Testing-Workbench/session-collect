"""默认规则种子逻辑（db.seed_default_rules）的单元测试（stub 掉真实 TDSQL）。"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.db import DEFAULT_RULES, Database, DatabaseError


class StubDB(Database):
    """记录 _execute 调用的 Database 桩。"""

    def __init__(self) -> None:
        super().__init__(Settings())
        self._initialized = True
        self._last_error = None
        self.calls: list[tuple[str, tuple | dict | None]] = []
        self.rows_by_select: dict[str, list[dict]] = {}

    def _execute(self, sql, params=None, *, fetch=False):  # type: ignore[override]
        self.calls.append((sql, params))
        if fetch:
            for frag, rows in self.rows_by_select.items():
                if frag in sql:
                    return rows
        return [] if fetch else 1


def test_default_rules_shape():
    """三条默认规则与需求一一对应：状态规则来自 core/kilo IdleReason 语义。"""

    assert [r["name"] for r in DEFAULT_RULES] == ["异常数据", "正常执行完成的数据", "工具错误率≥5%"]
    assert [r["category"] for r in DEFAULT_RULES] == ["state", "state", "threshold"]
    assert [r["pattern"] for r in DEFAULT_RULES] == ["error", "completed", "tool_error_rate>=0.05"]


def test_seed_inserts_missing_rules_only():
    db = StubDB()
    # 第一次：表里没有任何规则 → 三条全部写入
    seeded = db.seed_default_rules()
    assert seeded == 3
    inserts = [sql for sql, _ in db.calls if sql.startswith("INSERT INTO rule")]
    assert len(inserts) == 3
    assert db.calls[0][0].startswith("SELECT name FROM rule WHERE name IN")


def test_seed_is_idempotent():
    db = StubDB()
    # 表里已有全部默认规则 → 不再写入
    db.rows_by_select["SELECT name FROM rule WHERE name IN"] = [
        {"name": r["name"], "category": r["category"], "pattern": r["pattern"]} for r in DEFAULT_RULES
    ]
    assert db.seed_default_rules() == 0
    assert not [sql for sql, _ in db.calls if sql.startswith("INSERT INTO rule")]


def test_seed_partial_missing():
    db = StubDB()
    # 用户删掉了「异常数据」→ 重启后只补这一条，其余不覆盖
    db.rows_by_select["SELECT name FROM rule WHERE name IN"] = [
        {"name": "正常执行完成的数据", "category": "state", "pattern": "completed"},
        {"name": "工具错误率≥5%", "category": "threshold", "pattern": "tool_error_rate>=0.05"},
    ]
    assert db.seed_default_rules() == 1
    inserts = [(sql, params) for sql, params in db.calls if sql.startswith("INSERT INTO rule")]
    assert len(inserts) == 1
    assert inserts[0][1][0] == "异常数据"


def test_seed_propagates_db_error():
    class BrokenDB(StubDB):
        def _execute(self, sql, params=None, *, fetch=False):  # type: ignore[override]
            raise DatabaseError("TDSQL 不可用")

    db = BrokenDB()
    with pytest.raises(DatabaseError):
        db.seed_default_rules()

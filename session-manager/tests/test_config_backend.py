"""数据库后端选择（tdsql / mysql）配置测试。"""

from __future__ import annotations

from app.config import Settings


def test_default_backend_is_tdsql():
    settings = Settings.from_env(dotenv=None)
    assert settings.db_type == "tdsql"
    assert settings.backend_label == "tdsql"
    conn = settings.conn
    assert (conn.host, conn.port, conn.user, conn.database) == ("127.0.0.1", 3306, "root", "evaluation_collect")


def test_mysql_backend_switch():
    settings = Settings.from_env(dotenv=None)
    settings.db_type = "mysql"
    assert settings.backend_label == "mysql"
    conn = settings.conn
    assert (conn.host, conn.port, conn.user, conn.password) == ("127.0.0.1", 3306, "root", "tanglong1986")
    assert conn.database == "evaluation_collect"


def test_backends_are_independent():
    settings = Settings.from_env(dotenv=None)
    settings.tdsql_host = "tdsql.internal"
    settings.tdsql_password = "tdsql-pass"
    settings.mysql_host = "127.0.0.1"
    settings.mysql_password = "tanglong1986"

    assert settings.conn.host == "tdsql.internal"
    settings.db_type = "mysql"
    assert settings.conn.host == "127.0.0.1"
    assert settings.conn.password == "tanglong1986"


def test_masked_exposes_backend_type():
    settings = Settings.from_env(dotenv=None)
    masked = settings.masked()
    assert masked["db"]["type"] == "tdsql"
    assert masked["db"]["passwordSet"] is False
    settings.db_type = "mysql"
    assert settings.masked()["db"]["type"] == "mysql"
    assert settings.masked()["db"]["passwordSet"] is True

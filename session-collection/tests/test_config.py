"""配置解析测试（.env 解析 + 沙箱 ID 取值优先级）。"""

from __future__ import annotations

import os

from app.config import Settings, load_dotenv, parse_dotenv, resolve_sandbox_id


def test_parse_dotenv_handles_comments_quotes_and_export():
    values = parse_dotenv(
        """
        # 注释
        SANDBOX_ID=sbx-1
        export AGENT_BASE_URL="http://localhost:4096"
        REPORT_CALLBACK_TOKEN='tok'
        EMPTY=
        """
    )
    assert values["SANDBOX_ID"] == "sbx-1"
    assert values["AGENT_BASE_URL"] == "http://localhost:4096"
    assert values["REPORT_CALLBACK_TOKEN"] == "tok"
    assert values["EMPTY"] == ""


def test_load_dotenv_does_not_override_existing(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("SANDBOX_ID=from-file\nSCAN_ON_START=false\n", encoding="utf-8")
    monkeypatch.setenv("SANDBOX_ID", "from-env")
    monkeypatch.delenv("SCAN_ON_START", raising=False)

    applied = load_dotenv(path)
    assert "SANDBOX_ID" not in applied
    assert os.environ["SANDBOX_ID"] == "from-env"
    assert os.environ["SCAN_ON_START"] == "false"


def test_resolve_sandbox_id_priority(monkeypatch):
    for key in ("SANDBOX_ID", "TESTAGENT_SANDBOX_ID", "AGENT_SANDBOX_ID", "SANDBOX_SERVICE_ID", "SANDBOX_ID_ENV_KEY"):
        monkeypatch.delenv(key, raising=False)

    assert resolve_sandbox_id() == ""
    monkeypatch.setenv("TESTAGENT_SANDBOX_ID", "sbx-testagent")
    assert resolve_sandbox_id() == "sbx-testagent"
    monkeypatch.setenv("SANDBOX_ID", "sbx-direct")
    assert resolve_sandbox_id() == "sbx-direct"

    # 显式指定 key 时优先
    monkeypatch.setenv("CUSTOM_SB", "sbx-custom")
    monkeypatch.setenv("SANDBOX_ID_ENV_KEY", "CUSTOM_SB")
    assert resolve_sandbox_id() == "sbx-custom"


def test_resolve_sandbox_id_with_source(monkeypatch):
    from app.config import resolve_sandbox_id_with_source

    for key in ("SANDBOX_ID", "TESTAGENT_CLOUD_SERVICE_ID", "TESTAGENT_SANDBOX_ID", "SANDBOX_ID_ENV_KEY"):
        monkeypatch.delenv(key, raising=False)

    # 全部缺失：值为空且无来源
    assert resolve_sandbox_id_with_source() == ("", "")

    # 命中优先级最高的 key：来源标注该变量名
    monkeypatch.setenv("TESTAGENT_CLOUD_SERVICE_ID", "sbx-cloud-1")
    value, source = resolve_sandbox_id_with_source()
    assert value == "sbx-cloud-1"
    assert source == "env:TESTAGENT_CLOUD_SERVICE_ID"

    # 低优先级 key 也正确标注
    monkeypatch.delenv("TESTAGENT_CLOUD_SERVICE_ID")
    monkeypatch.setenv("SANDBOX_ID", "sbx-legacy")
    value, source = resolve_sandbox_id_with_source()
    assert value == "sbx-legacy"
    assert source == "env:SANDBOX_ID"

    # SANDBOX_ID_ENV_KEY 指定时来源带说明
    monkeypatch.setenv("CUSTOM_SB", "sbx-custom")
    monkeypatch.setenv("SANDBOX_ID_ENV_KEY", "CUSTOM_SB")
    value, source = resolve_sandbox_id_with_source()
    assert value == "sbx-custom"
    assert "SANDBOX_ID_ENV_KEY" in source


def test_settings_parsing_from_env(monkeypatch):
    monkeypatch.setenv("SANDBOX_ID", "sbx-x")
    monkeypatch.setenv("TOOL_ERROR_RATE_THRESHOLD", "0.08")
    monkeypatch.setenv("SCAN_ALIGN_TO_HOUR", "no")
    monkeypatch.setenv("SCAN_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("STATE_FILE", "tmp/state.json")

    settings = Settings.from_env(dotenv=None)
    assert settings.sandbox_id == "sbx-x"
    assert settings.tool_error_rate_threshold == 0.08
    assert settings.scan_align_to_hour is False
    assert settings.scan_interval_seconds == 60
    assert str(settings.state_file).endswith("state.json")
    assert settings.masked()["report"]["callbackUrl"] == "<dry-run>"

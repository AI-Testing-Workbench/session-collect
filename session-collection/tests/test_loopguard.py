"""Windows 事件循环噪声过滤测试。"""

from __future__ import annotations

import asyncio

from app.loopguard import _is_connection_teardown_noise, install_connection_reset_filter


def test_connection_reset_with_winerror_is_noise():
    exc = ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")
    exc.winerror = 10054  # type: ignore[attr-defined]
    assert _is_connection_teardown_noise({"exception": exc}) is True


def test_other_errors_are_not_noise():
    assert _is_connection_teardown_noise({"exception": ValueError("boom")}) is False
    assert _is_connection_teardown_noise({"exception": ConnectionRefusedError(10061)}) is False
    assert _is_connection_teardown_noise({}) is False


def test_filter_swallows_reset_and_delegates_others():
    loop = asyncio.new_event_loop()
    handled: list[dict] = []
    loop.set_exception_handler(lambda _loop, ctx: handled.append(ctx))
    try:
        install_connection_reset_filter(loop)
        reset = ConnectionResetError(10054, "reset")
        reset.winerror = 10054  # type: ignore[attr-defined]
        loop.call_exception_handler({"message": "Exception in callback", "exception": reset})
        assert handled == []  # 被过滤，没有落到默认处理器

        loop.call_exception_handler({"message": "boom", "exception": RuntimeError("x")})
        assert len(handled) == 1 and isinstance(handled[0]["exception"], RuntimeError)
    finally:
        loop.close()

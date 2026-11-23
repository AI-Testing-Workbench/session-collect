"""Windows asyncio 事件循环噪声过滤。

背景：Windows 默认的 ``ProactorEventLoop`` 在 keep-alive 连接被对端（agent /
session-manager）关闭后，会进入 ``_ProactorBasePipeTransport._call_connection_lost``
回调里 ``sock.shutdown()``，此时若连接已被 RST，会抛出
``ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接。``。

这个异常发生在连接销毁阶段，既不影响本次请求结果（响应已正常返回），也不影响
后续请求（httpx 会重建连接），但会在日志里打印一大段 traceback，掩盖真正的错误。

因此安装一个事件循环异常处理器：只吞掉"连接销毁阶段的 ConnectionReset/Aborted
（WinError 10053/10054/10038）"，其余异常仍交给默认处理器正常打印。
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

# 连接销毁阶段常见的"对端已关闭"错误码
_IGNORED_WINERRORS = {10038, 10053, 10054}


def _is_connection_teardown_noise(context: dict) -> bool:
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        winerror = getattr(exc, "winerror", None)
        if winerror is None or winerror in _IGNORED_WINERRORS:
            return True
    return False


def install_connection_reset_filter(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """在当前（或指定）事件循环上安装噪声过滤器；重复调用是安全的。"""

    loop = loop or asyncio.get_event_loop()
    previous = loop.get_exception_handler()

    def _handler(active_loop: asyncio.AbstractEventLoop, context: dict) -> None:
        if _is_connection_teardown_noise(context):
            logger.debug("忽略连接销毁阶段的网络异常: %s", context.get("exception"))
            return
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)

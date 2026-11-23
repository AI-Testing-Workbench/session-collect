"""时间窗口工具：本地自然日边界。

扫描只覆盖"当天"，而"当天"以**本地时区**的 00:00 为界（容器一般挂 UTC，
所以这里必须走 ``datetime.astimezone()`` 而不是裸 ``time.time()`` 的整除）。
"""

from __future__ import annotations

from datetime import datetime


def local_day_start_ms(now_ms: int) -> int:
    """返回 ``now_ms`` 所在本地自然日的 00:00（毫秒时间戳）。"""

    local = datetime.fromtimestamp(now_ms / 1000).astimezone()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)


def local_day_end_ms(now_ms: int) -> int:
    """返回 ``now_ms`` 所在本地自然日的次日 00:00（不含）。"""

    local = datetime.fromtimestamp(now_ms / 1000).astimezone()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    from datetime import timedelta

    return int((start + timedelta(days=1)).timestamp() * 1000)

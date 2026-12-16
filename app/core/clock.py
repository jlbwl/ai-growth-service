"""统一时间口径：东八区（UTC+8）naive datetime。

promo 库按北京时间墙钟存 `NOW()`，growth 必须同口径，否则同一瞬间在两边差 8 小时
（曾出现 growth 存 UTC、promo 存东八区，运维对账时以为漏单）。

约定：全系统落库时间一律 naive 东八区，禁止再直接用 `datetime.utcnow()`。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """当前东八区时间（naive，便于直接写入 MySQL DATETIME 列）。"""
    return datetime.now(CN_TZ).replace(tzinfo=None)

"""手动/定时拉取 promo 事件。

用法：
    python -m scripts.pull_events --once              # 拉一轮（systemd timer 调这个）
    python -m scripts.pull_events --once --limit 50   # 缩小每页条数
    python -m scripts.pull_events --status            # 只看游标状态，不发请求
    python -m scripts.pull_events --reset-cursor 0 --once   # 重置游标并重放

开关 `PROMO_ENABLE_EVENTS_PULL=false` 时直接退出（返回码 0），不发任何请求。
"""

from __future__ import annotations

import argparse
import json
import sys

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import get_session_factory
from app.services.events_pull import get_cursor, pull_once
from app.services.promo_client import PromoClient


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拉取 promo 事件到 growth inbound_events")
    parser.add_argument("--once", action="store_true", help="拉一轮后退出（默认行为）")
    parser.add_argument("--limit", type=int, default=100, help="每页条数（promo 上限 500）")
    parser.add_argument("--max-rounds", type=int, default=50, help="最多翻页轮次")
    parser.add_argument("--status", action="store_true", help="只打印游标状态")
    parser.add_argument("--reset-cursor", type=int, default=None, help="重置游标")
    args = parser.parse_args(argv)

    configure_logging()
    settings = get_settings()
    session = get_session_factory()()
    try:
        if args.reset_cursor is not None:
            row = get_cursor(session)
            row.cursor = max(0, args.reset_cursor)
            row.upper_bound = 0
            session.commit()
            print(json.dumps({"reset": True, "cursor": row.cursor}))
            return 0

        if args.status:
            row = get_cursor(session)
            print(json.dumps({"cursor": row.cursor, "upperBound": row.upper_bound}))
            return 0

        if not settings.promo_enable_events_pull:
            print(json.dumps({"skipped": True, "reason": "PROMO_ENABLE_EVENTS_PULL=false"}))
            return 0

        report = pull_once(
            session,
            PromoClient(),
            limit=max(1, min(args.limit, 500)),
            max_rounds=max(1, args.max_rounds),
        )
        print(json.dumps(report.as_dict(), ensure_ascii=False))
        return 1 if report.error else 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())

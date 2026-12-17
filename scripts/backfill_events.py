"""按 `inbound_events` 重放回填线索转化字段（只改 growth 本地表，可重跑）。

为什么需要重放而不是再拉一次 promo：
- `inbound_events.promo_seq` 是主键，`pull_once` 遇到已存在的 seq 直接跳过，
  再拉一遍只会得到 `duplicates`，**不会重新 apply** —— 这是历史事件一直停在
  unmatched 的原因；
- 本脚本按 seq 升序把已落库的事实重新 apply 一遍：先 `user.registered` 找回
  `promo_user_id`，再 `order.first_approved` 才能按 userId 命中；
- `apply_event` 只填空列（`registered_at` / `first_approved_at` 已有值不覆盖），
  所以脚本可反复执行，不会改坏已有数据。

用法：
    python -m scripts.backfill_events --dry-run   # 默认：只统计，不提交
    python -m scripts.backfill_events --apply     # 实际写入并提交
    python -m scripts.backfill_events --apply --mapping order_phone_hash.json

历史兼容：
- 2026-12-16 的 45 条 `order.first_approved` payload **没有 userId/phoneHash**，
  单纯重放无法命中任何线索。需要从 promo 只读导出一次 `orderId -> phoneHash`
  映射（不改 promo 任何数据、不碰订单状态机），用 `--mapping` 传入：
      SELECT o.id AS orderId, u.phoneHash
        FROM orders o JOIN users u ON u.id = o.userId
       WHERE o.id IN (...);   -- 由 inbound_events 里缺失关联键的 orderId 汇总
  映射文件形如 {"<orderId>": "<64位phoneHash>"}；只补充本次匹配用的 phoneHash，
  不写回 inbound_events，也不改 promo。

只处理 `user.registered` / `order.first_approved`（回填口径），不重放注销等副作用。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy import func, select

from app.core.logging import configure_logging
from app.db.models import InboundEvent, Lead
from app.db.session import get_session_factory
from app.services.events_pull import PullReport, apply_event

BACKFILL_TYPES = ("user.registered", "order.first_approved")


def _first_approved_count(session) -> int:
    # 会话 autoflush=False：统计前先 flush，否则刚 apply 的字段查不到
    session.flush()
    return int(
        session.execute(
            select(func.count()).select_from(Lead).where(Lead.first_approved_at.isnot(None))
        ).scalar_one()
    )


def _event_dict(row: InboundEvent) -> Dict[str, object]:
    occurred = row.occurred_at.strftime("%Y-%m-%d %H:%M:%S") if row.occurred_at else ""
    return {
        "seq": row.promo_seq,
        "type": row.event_type,
        "occurredAt": occurred,
        "payload": row.payload or {},
    }


def _load_mapping(path: Optional[str]) -> Dict[str, str]:
    """orderId → phoneHash（只读导出，用于补齐历史缺失关联键的事件）。"""
    if not path:
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("mapping 文件必须是 JSON 对象：{orderId: phoneHash}")
    mapping: Dict[str, str] = {}
    for order_id, phone_hash in raw.items():
        if isinstance(order_id, str) and isinstance(phone_hash, str) and phone_hash:
            mapping[order_id] = phone_hash.strip().lower()
    return mapping


def _with_mapping(event: Dict[str, object], mapping: Dict[str, str]) -> tuple[Dict[str, object], bool]:
    """给缺关联键的 first_approved 事件补 phoneHash（仅在内存里补，不写回事件表）。"""
    if event.get("type") != "order.first_approved" or not mapping:
        return event, False
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return event, False
    if payload.get("phoneHash") or payload.get("userId"):
        return event, False
    phone_hash = mapping.get(str(payload.get("orderId") or ""))
    if not phone_hash:
        return event, False
    return {**event, "payload": {**payload, "phoneHash": phone_hash}}, True


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按 inbound_events 重放回填线索转化字段")
    parser.add_argument("--apply", action="store_true", help="实际提交（不带则只统计）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不提交（默认行为）")
    parser.add_argument("--mapping", help="orderId→phoneHash 的 JSON 文件（补齐历史缺失关联键）")
    args = parser.parse_args(argv)
    apply_changes = bool(args.apply) and not bool(args.dry_run)
    mapping = _load_mapping(args.mapping)

    configure_logging()
    session = get_session_factory()()
    try:
        before = _first_approved_count(session)
        report = PullReport()
        rows = (
            session.execute(select(InboundEvent).order_by(InboundEvent.promo_seq.asc()))
            .scalars()
            .all()
        )

        scanned = 0
        mapped = 0
        for row in rows:
            if row.event_type not in BACKFILL_TYPES:
                continue
            scanned += 1
            event, used_mapping = _with_mapping(_event_dict(row), mapping)
            if used_mapping:
                mapped += 1
            apply_event(session, event, report)
            if apply_changes and scanned % 200 == 0:
                session.commit()

        after = _first_approved_count(session)
        if apply_changes:
            session.commit()
        else:
            session.rollback()

        print(
            json.dumps(
                {
                    "applied": apply_changes,
                    "scanned": scanned,
                    "mappedByFile": mapped,
                    "registeredApplied": report.registered,
                    "firstApprovedApplied": report.first_approved,
                    "unmatched": report.unmatched,
                    "unknownTypes": report.unknown_types,
                    "firstApprovedLeadsBefore": before,
                    "firstApprovedLeadsAfter": after,
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())

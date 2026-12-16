"""拉取 promo 事实事件（seq 游标 + upperBound 一致快照 + 3 秒安全延迟）。

游标规则（契约要求）：
- cursor 是 promo 的 event_outbox.seq，不是时间戳；
- 首轮不带 upperBound，服务端返回本轮快照上界，后续同轮原样回传，直到 hasMore=false；
- 未知事件类型跳过但推进游标，不得阻塞队列。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.db.models import Lead, PullCursor
from app.services.promo_client import PromoClient, PromoError

logger = get_logger(__name__)

CURSOR_NAME = "promo_events"
KNOWN_TYPES = {"user.registered", "order.first_approved", "user.deleted"}


def get_cursor(session: Session) -> PullCursor:
    cursor = session.get(PullCursor, CURSOR_NAME)
    if cursor is None:
        cursor = PullCursor(name=CURSOR_NAME, cursor=0, upper_bound=0)
        session.add(cursor)
        session.commit()
    return cursor


def apply_event(session: Session, event: Dict[str, Any]) -> None:
    etype = str(event.get("type", ""))
    payload = event.get("payload") or {}
    if etype == "user.registered":
        promo_user_id = str(payload.get("userId", ""))
        if promo_user_id:
            _mark_registered(session, promo_user_id)
    elif etype == "order.first_approved":
        # 质量信号：本系统只更新统计标记，不做业绩归属（归属属 promo 分佣域）
        logger.info("[events] 收到首单通过", {"orderId": payload.get("orderId", "")})
    elif etype == "user.deleted":
        logger.info("[events] 用户注销", {})
    else:
        logger.info("[events] 未知类型，跳过但推进游标", {"type": etype[:32]})


def _mark_registered(session: Session, promo_user_id: str) -> None:
    # 这里不做手机号反查（promo 不回传手机号），只标记已有线索的注册结果
    session.query(Lead).filter(Lead.promo_user_id == promo_user_id).update({"lead_status": "registered"})
    session.commit()


def pull_once(session: Session, client: Optional[PromoClient] = None) -> Dict[str, Any]:
    client = client or PromoClient()
    state = get_cursor(session)
    try:
        page = client.fetch_events(cursor=state.cursor, upper_bound=state.upper_bound)
    except PromoError as exc:
        logger.warning("[events] 拉取失败", {"status": exc.status_code, "code": exc.code})
        return {"ok": False, "error": str(exc)}

    events = page.get("events") or []
    for event in events:
        apply_event(session, event)

    state.cursor = int(page.get("nextCursor") or state.cursor)
    state.upper_bound = 0 if not page.get("hasMore") else int(page.get("upperBound") or 0)
    session.commit()
    logger.info(
        "[events] 拉取完成", {"count": len(events), "cursor": state.cursor, "hasMore": page.get("hasMore")}
    )
    return {"ok": True, "count": len(events), "cursor": state.cursor}

"""promo 事件拉取：seq 游标 + upperBound 一致快照。

契约要点（见 promo `internal/services/events.ts`）：
- 游标是 `event_outbox.seq`，不是时间戳（同秒多条不会漏）；
- 首轮不传 `upperBound`，服务端取 `MAX(seq)` 并回传；同一轮内原样回传，
  直到 `hasMore=false`，否则持续写入会让游标永远追不平；
- 未知事件类型**照存但跳过回填**，游标必须继续推进（不能被卡住）；
- 失败（超时/5xx）→ 本轮中止、**游标不前移**、记 last_error，下次从原游标重来。

幂等：`inbound_events.promo_seq` 是主键，重复拉取同一 seq 直接跳过；
因此 `cursor=0` 手动重放也安全。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.logging import get_logger
from app.db.models import InboundEvent, Lead, PullCursor
from app.services.promo_client import PromoClient, PromoError
from app.services.revocation import SOURCE_USER_DELETED, revoke_lead

logger = get_logger(__name__)

CURSOR_NAME = "promo_events"
# 三类都要处理：注册回填、首单回填、注销（撤回并清 PII）；其余类型只落 inbound_events
KNOWN_TYPES = {"user.registered", "order.first_approved", "user.deleted"}


@dataclass
class PullReport:
    rounds: int = 0
    fetched: int = 0
    stored: int = 0
    duplicates: int = 0
    unknown_types: int = 0
    registered: int = 0
    first_approved: int = 0
    deleted: int = 0
    unmatched: int = 0
    cursor_before: int = 0
    cursor_after: int = 0
    upper_bound: int = 0
    error: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "rounds": self.rounds,
            "fetched": self.fetched,
            "stored": self.stored,
            "duplicates": self.duplicates,
            "unknownTypes": self.unknown_types,
            "registered": self.registered,
            "firstApproved": self.first_approved,
            "deleted": self.deleted,
            "unmatched": self.unmatched,
            "cursorBefore": self.cursor_before,
            "cursorAfter": self.cursor_after,
            "upperBound": self.upper_bound,
            "error": self.error,
        }


def parse_cn_datetime(value: str) -> Optional[datetime]:
    """promo 回传的是东八区墙钟文本（可带毫秒），解析成 naive 东八区。"""
    text = (value or "").strip().replace("T", " ").replace("Z", "")
    if not text:
        return None
    if "+" in text:
        text = text.split("+", 1)[0].strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def get_cursor(session: Session, name: str = CURSOR_NAME) -> PullCursor:
    row = session.get(PullCursor, name)
    if row is None:
        row = PullCursor(name=name, cursor=0, upper_bound=0, updated_at=now_cn())
        session.add(row)
        session.commit()
    return row


def _store_event(session: Session, event: Dict[str, Any]) -> bool:
    """写入原始事件；已存在返回 False（幂等）。"""
    try:
        seq = int(event.get("seq") or 0)
    except (TypeError, ValueError):
        return False
    if seq <= 0:
        return False
    if session.get(InboundEvent, seq) is not None:
        return False
    payload = event.get("payload")
    session.add(
        InboundEvent(
            promo_seq=seq,
            event_id=str(event.get("eventId") or ""),
            event_type=str(event.get("type") or ""),
            occurred_at=parse_cn_datetime(str(event.get("occurredAt") or "")),
            payload=payload if isinstance(payload, (dict, list)) else {},
            received_at=now_cn(),
        )
    )
    return True


def _match_leads(session: Session, payload: Dict[str, Any]) -> list[Lead]:
    """把事件映射回线索。

    优先 phoneHash（promo 注册时能算，且是两侧唯一的公共键）；
    退化到 userId（仅对"留资时已匹配到用户"的线索有效）。
    两者都没有时无法关联——事件仍然落库，等 promo 补字段后可重放回填。
    """
    phone_hash = str(payload.get("phoneHash") or "")
    if phone_hash:
        stmt = select(Lead).where(Lead.phone_hash == phone_hash)
        return list(session.execute(stmt).scalars().all())
    user_id = str(payload.get("userId") or "")
    if user_id:
        stmt = select(Lead).where(Lead.promo_user_id == user_id)
        return list(session.execute(stmt).scalars().all())
    return []


def apply_event(session: Session, event: Dict[str, Any], report: PullReport) -> None:
    """把一条事件应用到本地线索；未知类型只计数，不影响游标推进。"""
    etype = str(event.get("type") or "")
    if etype not in KNOWN_TYPES:
        report.unknown_types += 1
        return
    payload = event.get("payload")
    if not isinstance(payload, dict):
        report.unmatched += 1
        return

    occurred = parse_cn_datetime(str(event.get("occurredAt") or "")) or now_cn()
    # 会话是 autoflush=False：同一页里"先注册、后首单"两条事件必须显式 flush，
    # 否则后一条按 promo_user_id 查库时看不到前一条刚补上的 userId（会继续 unmatched）。
    session.flush()
    leads = _match_leads(session, payload)
    if not leads:
        report.unmatched += 1
        logger.info("[events] %s 无匹配线索 seq=%s", etype, event.get("seq"))
        return

    user_id = str(payload.get("userId") or "")
    for lead in leads:
        if etype == "user.registered":
            at = parse_cn_datetime(str(payload.get("registeredAt") or "")) or occurred
            if lead.registered_at is None:
                lead.registered_at = at
                report.registered += 1
            if user_id and not lead.promo_user_id:
                lead.promo_user_id = user_id
        elif etype == "order.first_approved":
            at = parse_cn_datetime(str(payload.get("approvedAt") or "")) or occurred
            if lead.first_approved_at is None:
                lead.first_approved_at = at
                report.first_approved += 1
        elif etype == "user.deleted":
            # 注销 = 撤回同意：墓碑 + 清 PII + 审计（与管理端撤回走同一条服务）
            if lead.consent_revoked_at is None:
                revoke_lead(
                    session,
                    lead,
                    source=SOURCE_USER_DELETED,
                    operator="promo-events",
                    reason="promo 用户已注销",
                )
                report.deleted += 1


def pull_once(
    session: Session,
    client: Optional[PromoClient] = None,
    *,
    limit: int = 100,
    max_rounds: int = 50,
    name: str = CURSOR_NAME,
) -> PullReport:
    """拉一轮（内部按 hasMore 循环到本轮上界）。返回统计，失败时 error 非空且游标未动。"""
    client = client or PromoClient()
    state = get_cursor(session, name)
    report = PullReport(cursor_before=state.cursor, upper_bound=state.upper_bound)

    while report.rounds < max_rounds:
        report.rounds += 1
        try:
            page = client.fetch_events(
                cursor=state.cursor, limit=limit, upper_bound=state.upper_bound
            )
        except PromoError as exc:
            # 关键：不提交、不推进游标，下次从同一位置重来
            session.rollback()
            report.error = f"{exc}"
            logger.error("[events] 拉取失败 cursor=%s reason=%s", state.cursor, exc)
            break

        events = page.get("events") or []
        report.fetched += len(events)
        for event in events:
            if not isinstance(event, dict):
                continue
            if _store_event(session, event):
                report.stored += 1
                apply_event(session, event, report)
            else:
                report.duplicates += 1

        upper_bound = int(page.get("upperBound") or 0)
        next_cursor = int(page.get("nextCursor") or state.cursor)
        has_more = bool(page.get("hasMore"))

        state.cursor = next_cursor
        # 追平本轮上界 → 重置，下一轮重新取快照；否则锁定本轮上界
        state.upper_bound = 0 if (not has_more and next_cursor >= upper_bound) else upper_bound
        state.updated_at = now_cn()
        session.commit()

        report.upper_bound = state.upper_bound or upper_bound
        if not has_more:
            break

    report.cursor_after = state.cursor
    if report.rounds >= max_rounds and not report.error:
        report.error = f"达到最大轮次 {max_rounds}，本轮未追平"
        logger.warning("[events] %s", report.error)
    return report

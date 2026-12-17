"""撤回同意 / 账号注销：先打墓碑，再清 PII，全过程留审计。

顺序不可颠倒（合规硬要求）：
1. **先标记**：`leads.consent_revoked_at` + `lead_status=revoked` 与一条
   `lead_revocations`（status=marked）在同一事务提交。提交后这条线索就不可能再被
   联系/匹配，即使后续清理失败也不会"看起来还在用"；
2. **后清理**：清空 `phone_hash` / `phone_tail` / `consent_ip` / `consent_user_agent` /
   `promo_user_id`（与 promo `revokeConsent` 的字段口径一致），以及同一线索会话下
   `messages.phone_e164` 里尚未确认的号码原值；正文在写入时已是掩码，不做二次改写；
3. **留审计**：清理完成回写 `pii_cleared_at` 与 `cleared_fields`（只存字段名）；
   失败则 `status=cleanup_failed` + 错误类型，墓碑仍在，可重试清理。

不改 `users.phone`（账号数据属 promo），不改订单/资金任何状态。
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.models import Conversation, Lead, LeadRevocation, Message

logger = get_logger(__name__)

SOURCE_PROMO_ADMIN = "promo_admin"
SOURCE_USER_DELETED = "user.deleted"
SOURCE_INTERNAL = "internal"
SOURCES = (SOURCE_PROMO_ADMIN, SOURCE_USER_DELETED, SOURCE_INTERNAL)

# 与 promo 侧 revokeConsent 清理的字段一一对应；顺序即审计里 clearedFields 的顺序
PII_TEXT_FIELDS = ("phone_tail", "consent_ip", "consent_user_agent")
PII_NULLABLE_FIELDS = ("phone_hash", "promo_user_id")


def new_audit_id() -> str:
    return f"rev_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def _clear_pii(session: Session, lead: Lead) -> List[str]:
    """清空可识别个人的列；返回实际被清空的字段名（只记名，不记值）。"""
    cleared: List[str] = []
    for field in PII_NULLABLE_FIELDS:
        if getattr(lead, field) is not None:
            setattr(lead, field, None)
            cleared.append(field)
    for field in PII_TEXT_FIELDS:
        if getattr(lead, field):
            setattr(lead, field, "")
            cleared.append(field)

    conversation_ids = list(
        session.execute(select(Conversation.id).where(Conversation.lead_id == lead.id)).scalars()
    )
    if conversation_ids:
        # 聊天内留资的"待确认号码"原值：撤回后必须一并清掉，不能等用户再回复
        affected = (
            session.query(Message)
            .filter(
                Message.conversation_id.in_(conversation_ids),
                Message.phone_e164.isnot(None),
            )
            .update({Message.phone_e164: None}, synchronize_session=False)
        )
        if affected:
            cleared.append("messages.phone_e164")
    return cleared


def revoke_lead(
    session: Session,
    lead: Lead,
    *,
    source: str,
    operator: str = "",
    reason: str = "",
) -> Dict[str, Any]:
    """墓碑 + 清理 + 审计。幂等：重复调用会复用墓碑，并把未完成的清理补做。"""
    if source not in SOURCES:
        source = SOURCE_INTERNAL

    already_revoked = lead.consent_revoked_at is not None
    audit_id = new_audit_id()
    audit = LeadRevocation(
        id=audit_id,
        lead_id=lead.id,
        source=source[:24],
        operator=(operator or "")[:64],
        reason=(reason or "")[:255],
        status="marked",
        marked_at=now_cn(),
        created_at=now_cn(),
    )
    session.add(audit)

    if not already_revoked:
        lead.consent_revoked_at = audit.marked_at
        lead.lead_status = "revoked"
        lead.match_status = "revoked"
    # 先把墓碑与审计落盘：清理失败也不能回滚掉"已撤回"这个事实
    session.commit()

    try:
        cleared = _clear_pii(session, lead)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - 清理失败要落审计并让调用方重试
        session.rollback()
        failed = session.get(LeadRevocation, audit_id)
        if failed is not None:
            failed.status = "cleanup_failed"
            failed.error = type(exc).__name__[:255]
            session.commit()
        logger.error(
            "[revoke] 墓碑已生效但 PII 清理失败 leadId=%s source=%s error=%s",
            lead.id,
            source,
            type(exc).__name__,
        )
        raise AppError("撤回已标记，但个人数据清理未完成，请稍后重试", 6500, 500) from None

    saved = session.get(LeadRevocation, audit_id)
    if saved is not None:
        saved.status = "cleared"
        saved.pii_cleared_at = now_cn()
        saved.cleared_fields = cleared
        session.commit()

    logger.info(
        "[revoke] 已撤回并清理 leadId=%s source=%s already=%s fields=%s",
        lead.id,
        source,
        already_revoked,
        len(cleared),
    )
    return {
        "leadId": lead.id,
        "revoked": True,
        "alreadyRevoked": already_revoked,
        "piiCleared": True,
        "clearedFields": cleared,
        "auditId": saved.id if saved is not None else "",
        "revokedAt": (lead.consent_revoked_at or audit.marked_at).isoformat(),
    }

"""线索服务：同步 promo + 本地落库。

边界（重要）：
- **本系统不计算手机号哈希、不持有 PHONE_HASH_KEY**：哈希由 promo 用它的
  `INTERNAL_PHONE_HASH_KEY` 算好，随 `internal/v1/leads` 响应回传；本地只存返回值；
- 明文手机号只在内存里活到调用 promo 为止，**不落库、不进日志**；
- **快速失败**：promo 不可用时**不落半条线索**（不写 phone_hash=NULL 的记录），
  直接抛错让接口返回 503。理由：一条没有哈希、也无法重试的线索是"假数据"，
  既不能去重也不能回流，还会让运营误以为已经收到留资；
- 错误分级：网络/超时/5xx/限流 → 统一 503 + "系统繁忙"；promo 的 4xx 业务拒绝 →
  回显它的原因（那是用户能理解并修正的，如手机号不可用）；
- 不写 promo 的库，只调它的 internal 接口。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, UpstreamRejected, UpstreamUnavailable
from app.core.logging import get_logger
from app.core.phone import normalize_phone
from app.db.models import Lead
from app.services.promo_client import PromoClient, PromoError

logger = get_logger(__name__)

CONSENT_SOURCES = ("h5_form", "wecom_session", "manual_import", "other")

# 这些 4xx 的原因对用户可解释（输入问题），可以原样回显；
# 401/403/404/405 属于双方配置或契约问题，回显只会暴露内部状态，一律按不可用处理。
_REPLAYABLE_STATUS = (400, 409, 422)


@dataclass
class ConsentInput:
    version: str
    text_hash: str
    source: str


@dataclass
class CreateLeadResult:
    """lead 为 None 表示手机号本身不合法（校验未过，未调用 promo）。"""

    lead: Optional[Lead]
    normalized_phone: str
    error_reason: str = ""


def new_lead_id() -> str:
    return f"lead_{int(datetime.utcnow().timestamp() * 1000)}_{uuid.uuid4().hex[:8]}"


def find_by_phone_hash(session: Session, phone_hash: str) -> Optional[Lead]:
    stmt = select(Lead).where(Lead.phone_hash == phone_hash).order_by(Lead.created_at.asc()).limit(1)
    return session.execute(stmt).scalars().first()


def build_promo_payload(
    *,
    lead_id: str,
    channel: str,
    campaign_id: str,
    phone: str,
    consent: ConsentInput,
    occurred_at: datetime,
    phone_verified: bool = False,
) -> Dict[str, Any]:
    """组装 promo `POST /internal/v1/leads` 请求体。

    `phone` 是**明文**，只出现在这一次请求体里：不进日志、不落库、不缓存。
    """
    return {
        "leadId": lead_id,
        "phone": phone,
        "channel": channel,
        "campaignId": campaign_id,
        "phoneVerified": phone_verified,
        "consent": {
            "version": consent.version,
            "textHash": consent.text_hash,
            "source": consent.source,
            "acceptedAt": occurred_at.isoformat() + "Z",
        },
        "occurredAt": occurred_at.isoformat() + "Z",
    }


def create_lead(
    session: Session,
    *,
    channel: str,
    campaign_id: str,
    phone: str,
    consent: ConsentInput,
    client: Optional[PromoClient] = None,
    request_id: str = "",
    client_ip: str = "",
    user_agent: str = "",
) -> CreateLeadResult:
    """校验 → 调 promo（promo 算哈希并落 lead_source）→ 用返回值落本地 leads。

    顺序不可颠倒：本地要存的 `phoneHash` / `phoneTail` 只有 promo 能给。
    promo 失败就**整体失败**（抛 AppError，调用方返回 5xx/4xx），本地不写任何行——
    半条线索既不能去重也不能回流，只会让运营误以为留资成功。
    """
    normalized = normalize_phone(phone)
    if not normalized.ok:
        return CreateLeadResult(lead=None, normalized_phone="", error_reason=normalized.reason)

    client = client or PromoClient()
    now = datetime.utcnow()
    lead_id = new_lead_id()

    try:
        promo_data = client.upsert_lead(
            build_promo_payload(
                lead_id=lead_id,
                channel=channel,
                campaign_id=campaign_id,
                phone=normalized.value,
                consent=consent,
                occurred_at=now,
            )
        )
    except PromoError as exc:
        logger.warning(
            "[lead] promo 调用失败 leadId=%s status=%s code=%s retryable=%s reason=%s",
            lead_id,
            exc.status_code,
            exc.code,
            exc.retryable,
            str(exc),
        )
        raise translate_promo_error(exc) from None

    promo_hash = str(promo_data.get("phoneHash") or "") or None
    if not promo_hash:
        # 契约要求必返 phoneHash；缺字段说明对端不兼容，属于内部故障，不回显给用户
        logger.error("[lead] promo 响应缺少 phoneHash leadId=%s", lead_id)
        raise UpstreamUnavailable()

    promo_tail = str(promo_data.get("phoneTail") or "")
    # 首触判定按 promo 回传的哈希在本地比：哈希值来源是 promo，但"是否本系统首条"仍由本地判定
    prior = find_by_phone_hash(session, promo_hash)

    lead = Lead(
        id=lead_id,
        phone_hash=promo_hash,
        phone_tail=promo_tail,
        channel=channel,
        campaign_id=campaign_id,
        consent_version=consent.version,
        consent_text_hash=consent.text_hash,
        consent_source=consent.source,
        consent_at=now,
        consent_ip=client_ip[:64],
        consent_user_agent=user_agent[:512],
        match_status=str(promo_data.get("matchStatus") or "unknown"),
        lead_status=str(promo_data.get("leadStatus") or "pending"),
        promo_user_id=promo_data.get("promoUserId") or None,
        is_first_touch=prior is None,
        promo_sync_status="synced",
        promo_synced_at=now,
        expire_at=now + timedelta(days=180),
    )
    session.add(lead)
    session.commit()

    # 只记 ID 与状态：任何手机号/哈希明文都不进日志
    logger.info(
        "[lead] 已落库 leadId=%s channel=%s firstTouch=%s requestId=%s",
        lead.id,
        channel,
        lead.is_first_touch,
        request_id,
    )
    return CreateLeadResult(lead=lead, normalized_phone=normalized.value)


def translate_promo_error(exc: PromoError) -> AppError:
    """把 promo 的失败翻译成对外的两种错误。

    - 网络/超时/5xx/限流/内部配置缺失 → `UpstreamUnavailable`（503 + "系统繁忙"），
      细节只进日志，避免把"我们连不上 promo"或密钥问题暴露给填表用户；
    - promo 明确拒绝的 4xx（400/409/422）→ `UpstreamRejected`（400 + 原因为 promo 的 message），
      这类通常是输入问题（如手机号不可用），回显才有意义。
    """
    if exc.retryable or exc.status_code == 0 or exc.status_code >= 500:
        return UpstreamUnavailable()
    if exc.status_code in _REPLAYABLE_STATUS:
        return UpstreamRejected(str(exc) or "请求未被接受", exc.code or 6504)
    return UpstreamUnavailable()


def revoke_lead(session: Session, phone_hash: str, reason: str,
                client: Optional[PromoClient] = None) -> Dict[str, Any]:
    """撤回同意：本地清 PII 列 + 调 promo 同步撤回。"""
    client = client or PromoClient()
    lead = find_by_phone_hash(session, phone_hash)
    if lead is None:
        return {"revoked": False, "reason": "not_found"}

    lead.consent_revoked_at = datetime.utcnow()
    lead.lead_status = "revoked"
    lead.phone_hash = None
    lead.phone_tail = ""
    session.commit()

    try:
        result = client.revoke_consent(phone_hash, reason, datetime.utcnow().isoformat() + "Z")
    except PromoError as exc:
        logger.warning("[leave] 撤回同步 promo 失败", {"status": exc.status_code, "code": exc.code})
        return {"revoked": True, "promoSynced": False}
    return {"revoked": True, "promoSynced": True, "promoResult": result}

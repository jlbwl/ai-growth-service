"""线索服务：同步 promo + 本地落库。

边界（重要）：
- **本系统不计算手机号哈希、不持有 PHONE_HASH_KEY**：哈希由 promo 用它的
  `INTERNAL_PHONE_HASH_KEY` 算好，随 `internal/v1/leads` 响应回传；本地只存返回值；
- 明文手机号只在内存里活到调用 promo 为止，**不落库、不进日志**；
- 同步失败不丢线索：promo_sync_status 置 failed + 错误摘要（此时没有 promo 哈希，
  phone_hash 为 NULL，后续对账靠 leadId 与 promo 侧记录比对）；
- 不写 promo 的库，只调它的 internal 接口。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.phone import normalize_phone
from app.db.models import Lead
from app.services.promo_client import PromoClient, PromoError

logger = get_logger(__name__)

CONSENT_SOURCES = ("h5_form", "wecom_session", "manual_import", "other")


@dataclass
class ConsentInput:
    version: str
    text_hash: str
    source: str


@dataclass
class CreateLeadResult:
    lead: Optional[Lead]
    normalized_phone: str
    error_reason: str = ""
    synced: bool = False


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
    因此 promo 不可用时会先落一条"无哈希"的失败记录，保证线索本身不丢。
    """
    normalized = normalize_phone(phone)
    if not normalized.ok:
        return CreateLeadResult(lead=None, normalized_phone="", error_reason=normalized.reason)

    client = client or PromoClient()
    now = datetime.utcnow()
    lead_id = new_lead_id()

    promo_data: Dict[str, Any] = {}
    sync_status = "synced"
    sync_error = ""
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
        if not promo_data.get("phoneHash"):
            # 契约要求必返；缺字段说明对端不兼容，按失败处理而不是存一条无哈希的"假成功"
            sync_status = "failed"
            sync_error = "promo 响应缺少 phoneHash"
    except PromoError as exc:
        sync_status = "failed"
        sync_error = str(exc)[:255]

    promo_hash = str(promo_data.get("phoneHash") or "") or None
    promo_tail = str(promo_data.get("phoneTail") or "")
    # 首触判定按 promo 回传的哈希在本地比：哈希值来源是 promo，但"是否本系统首条"仍由本地判定
    prior = find_by_phone_hash(session, promo_hash) if promo_hash else None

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
        is_first_touch=(prior is None) if promo_hash else False,
        promo_sync_status=sync_status,
        promo_sync_error=sync_error,
        promo_synced_at=now if sync_status == "synced" else None,
        expire_at=now + timedelta(days=180),
    )
    session.add(lead)
    session.commit()

    # 只记 ID 与状态：任何手机号/哈希明文都不进日志
    logger.info(
        "[lead] 已落库 leadId=%s channel=%s sync=%s firstTouch=%s requestId=%s",
        lead.id,
        channel,
        sync_status,
        lead.is_first_touch,
        request_id,
    )
    if sync_status == "failed":
        logger.warning("[lead] promo 同步失败 leadId=%s reason=%s", lead.id, sync_error)
    return CreateLeadResult(
        lead=lead, normalized_phone=normalized.value, synced=sync_status == "synced"
    )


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

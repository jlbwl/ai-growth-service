"""线索服务：本地落库 + 同步 promo。

边界（重要）：
- 本系统只存 phoneHash / phoneTail，**不存明文手机号**；明文只在内存里活到调用 promo 为止；
- 同步失败不丢线索：promo_sync_status 置 failed + 错误摘要，后续可重试；
- 不写 promo 的库，只调它的 internal 接口。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.phone import hash_phone, normalize_phone, phone_tail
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


def new_lead_id() -> str:
    return f"lead_{int(datetime.utcnow().timestamp() * 1000)}_{uuid.uuid4().hex[:8]}"


def find_by_phone_hash(session: Session, phone_hash: str) -> Optional[Lead]:
    stmt = select(Lead).where(Lead.phone_hash == phone_hash).order_by(Lead.created_at.asc()).limit(1)
    return session.execute(stmt).scalars().first()


def create_lead(
    session: Session,
    *,
    channel: str,
    campaign_id: str,
    phone: str,
    consent: ConsentInput,
    request_id: str = "",
    client_ip: str = "",
    user_agent: str = "",
) -> CreateLeadResult:
    settings = get_settings()
    normalized = normalize_phone(phone)
    if not normalized.ok:
        return CreateLeadResult(lead=None, normalized_phone="", error_reason=normalized.reason)

    if not settings.phone_hash_key:
        raise RuntimeError("PHONE_HASH_KEY 未配置，无法计算手机号哈希（必须与 promo 侧一致）")

    p_hash = hash_phone(normalized.value, settings.phone_hash_key)
    prior = find_by_phone_hash(session, p_hash)
    now = datetime.utcnow()

    lead = Lead(
        id=new_lead_id(),
        phone_hash=p_hash,
        phone_tail=phone_tail(normalized.value),
        channel=channel,
        campaign_id=campaign_id,
        consent_version=consent.version,
        consent_text_hash=consent.text_hash,
        consent_source=consent.source,
        consent_at=now,
        consent_ip=client_ip[:64],
        consent_user_agent=user_agent[:512],
        match_status="unknown",
        lead_status="pending",
        is_first_touch=prior is None,
        promo_sync_status="pending",
        expire_at=now + timedelta(days=180),
    )
    session.add(lead)
    session.commit()

    logger.info("[lead] 本地已落库", {"leadId": lead.id, "channel": channel, "campaign": campaign_id,
                                     "isFirstTouch": lead.is_first_touch, "requestId": request_id})
    return CreateLeadResult(lead=lead, normalized_phone=normalized.value)


def build_promo_payload(lead: Lead, normalized_phone: str, phone_verified: bool = False) -> Dict[str, Any]:
    return {
        "leadId": lead.id,
        "phone": normalized_phone,
        "channel": lead.channel,
        "campaignId": lead.campaign_id,
        "phoneVerified": phone_verified,
        "consent": {
            "version": lead.consent_version,
            "textHash": lead.consent_text_hash,
            "source": lead.consent_source,
            "acceptedAt": lead.consent_at.isoformat() + "Z",
        },
        "occurredAt": lead.created_at.isoformat() + "Z",
    }


def sync_lead_to_promo(session: Session, lead: Lead, normalized_phone: str,
                       client: Optional[PromoClient] = None, phone_verified: bool = False) -> bool:
    """把线索推给 promo。失败只标记，不抛给用户（用户不该为后台同步失败买单）。"""
    client = client or PromoClient()
    try:
        data = client.upsert_lead(build_promo_payload(lead, normalized_phone, phone_verified))
    except PromoError as exc:
        lead.promo_sync_status = "failed"
        lead.promo_sync_error = str(exc)[:255]
        session.commit()
        logger.warning(
            "[lead] 同步 promo 失败", {"leadId": lead.id, "status": exc.status_code, "code": exc.code}
        )
        return False

    lead.promo_sync_status = "synced"
    lead.promo_synced_at = datetime.utcnow()
    lead.match_status = str(data.get("matchStatus") or "unknown")
    lead.lead_status = str(data.get("leadStatus") or lead.lead_status)
    lead.promo_user_id = data.get("promoUserId") or None
    # 注意：is_first_touch 是"同一手机号在本系统是否首条线索"，由本地判定；
    # promo 的 isNewLead 是"该 leadId 是否新建"，两者语义不同，不能用它覆盖。
    session.commit()
    logger.info("[lead] 已同步 promo", {"leadId": lead.id, "matchStatus": lead.match_status})
    return True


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

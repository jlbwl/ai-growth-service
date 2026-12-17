"""聊天内双确认留资：识别号码 → 征询同意 → 同意后建线索。

为什么不在识别到号码时直接建线索：
- 留资需要可追溯的同意记录（《个人信息处理规则》口径）；聊天里直接把号码当留资
  提交，等于"用户发了个号码"就当成同意，合规上站不住。

为什么不在库里另存一份"待确认号码"：
- 只保留**一条**记录：用户那条入站消息本身（`messages.phone_e164`），
  消息正文仍按掩码落库；同意时从"同一会话 + 同一渠道 + TTL 内"的最近一条带号码的
  入站消息里取原值，提交给 promo 后立刻把该列清空。
- 过期（默认 1800s，与上下文 TTL 一致）后不再自动使用该号码，用户需要重新发一次。

拒绝的语义：用户回「不同意/拒绝」→ 清除待确认号码 + 明确告知不会使用。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger, mask_phone
from app.core.phone import normalize_phone
from app.db.models import Conversation, Lead, Message
from app.services.leads import ConsentInput, create_lead
from app.services.promo_client import PromoClient

logger = get_logger(__name__)

# promo 客户端工厂：生产按配置新建，测试用 monkeypatch 换成桩，避免真的发网络请求
_promo_factory = PromoClient

CHANNEL_KF = "wecom_kf"

# 聊天内的同意口径复用留资页：同一份《个人信息处理规则》，措辞只改"填写"为"提供"
CONSENT_VERSION = "2026-12-17"
CONSENT_TEXT = (
    "我已阅读并同意《个人信息处理规则》，同意平台使用我提供的手机号与我联系，"
    "并用于账号注册、业务办理与流程通知；未完成注册时可能通过电话或微信回访。"
    "我可随时要求删除或撤回同意。"
)
CONSENT_TEXT_HASH = hashlib.sha256(CONSENT_TEXT.encode("utf-8")).hexdigest()

AGREE_PATTERN = re.compile(r"^(同意|我同意|同意并继续|同意哦|同意呀)[哈啊呀哦。！!，,\s]*$")
DECLINE_PATTERN = re.compile(r"^(不同意|拒绝|不用了|不需要|取消|别联系我)[哈啊呀哦。！!，,\s]*$")

CONSENT_PROMPT = (
    "看到你留下的号码（尾号 {tail}），方便我们联系并帮你完成账号注册吗？"
    "回复「同意」即表示你同意《个人信息处理规则》：平台可用该号码与你联系，"
    "并用于账号注册、业务办理与流程通知，你可随时要求删除或撤回同意。"
)
REGISTERED_REPLY = "已登记啦，稍后会有同事联系你哈。"
DUPLICATE_REPLY = "这个号码已经登记过了哈，同事会尽快联系你。"
DECLINED_REPLY = "好的，不会使用你提供的这个号码。还有注册、交单或者审核进度的问题，随时问我哈。"
INVALID_PHONE_REPLY = "这个号码好像不太对，你确认下是 11 位手机号吗？也可以重新发一次。"
BUSY_REPLY = "系统有点忙，刚才的号码我这边没登记成功，稍后再回复「同意」我再试一次哈。"

# 两侧不能是数字：身份证号这类 18 位长串里也可能出现"像手机号"的子串，
# 不做边界判定会把证件号误认成号码（这个坑由测试用例抓出来）。
_CANDIDATE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_SEPARATORS = re.compile(r"[\s\-－()（）·.]")
DEDUPE_WINDOW = timedelta(hours=24)


@dataclass
class TurnResult:
    """action：none 表示不是留资相关的一轮，交给正常的答疑流程。"""

    action: str = "none"
    reply: str = ""
    phone: str = ""  # 仅 action=prompt 时返回，用于把原值挂到那条入站消息上


def detect_phone(text: str) -> str:
    """从一句人话里认出手机号（找不到返回空串）。"""
    cleaned = _SEPARATORS.sub("", text or "")
    match = _CANDIDATE.search(cleaned)
    if not match:
        return ""
    normalized = normalize_phone(match.group(0))
    return normalized.value if normalized.ok else ""


def _ttl_seconds() -> int:
    ttl = int(get_settings().chat_context_ttl_seconds or 0)
    return ttl if ttl > 0 else 1800


def pending_phone_message(
    db: Session, conv_id: str, channel: str, when: datetime
) -> Optional[Message]:
    """同一会话、同一渠道、TTL 内最近一条带号码的入站消息。"""
    cutoff = when - timedelta(seconds=_ttl_seconds())
    return (
        db.query(Message)
        .filter(
            Message.conversation_id == conv_id,
            Message.channel == channel,
            Message.direction == "inbound",
            Message.phone_e164.isnot(None),
            Message.occurred_at > cutoff,
        )
        .order_by(Message.occurred_at.desc(), Message.created_at.desc())
        .first()
    )


def _recent_duplicate(db: Session, channel: str, phone: str, when: datetime) -> bool:
    """24 小时内同渠道同号码已登记过。

    本系统不持有手机号哈希密钥（哈希由 promo 算），因此这里用"渠道 + 后四位 + 24h"
    做近似判定；精确去重仍由 promo 侧的 `(channel, campaign_id, phone_hash)` 兜底。
    """
    tail = phone[-4:]
    return (
        db.query(Lead)
        .filter(
            Lead.channel == channel,
            Lead.phone_tail == tail,
            Lead.created_at >= when - DEDUPE_WINDOW,
        )
        .first()
        is not None
    )


def _campaign_id(db: Session, conv_id: str) -> str:
    conv = db.get(Conversation, conv_id)
    return (conv.campaign_id if conv is not None else "") or ""


def handle_turn(
    db: Session, conv_id: str, channel: str, text: str, when: datetime
) -> TurnResult:
    """留资相关的三种输入：同意、拒绝、给出号码。其余返回 action=none。"""
    stripped = (text or "").strip()

    if AGREE_PATTERN.match(stripped):
        pending = pending_phone_message(db, conv_id, channel, when)
        if pending is None:
            return TurnResult()  # 没有待确认号码：交给正常答疑（例如"同意"式寒暄）
        phone = pending.phone_e164 or ""
        pending.phone_e164 = None  # 无论成败都只用一次，避免被反复消费
        db.commit()
        if not phone:
            return TurnResult()
        if _recent_duplicate(db, channel, phone, when):
            logger.info("[lead] 24h 内重复提交 channel=%s tail=%s", channel, phone[-4:])
            return TurnResult(action="duplicate", reply=DUPLICATE_REPLY)
        try:
            result = create_lead(
                db,
                channel=channel,
                campaign_id=_campaign_id(db, conv_id),
                phone=phone,
                consent=ConsentInput(
                    version=CONSENT_VERSION,
                    text_hash=CONSENT_TEXT_HASH,
                    source="wecom_session" if channel == CHANNEL_KF else "h5_form",
                ),
                request_id=f"chat:{channel}:{conv_id}:{int(when.timestamp())}",
                client=_promo_factory(),
            )
        except AppError:
            logger.warning("[lead] 聊天留资失败 channel=%s tail=%s", channel, phone[-4:])
            return TurnResult(action="lead_error", reply=BUSY_REPLY)
        if result.lead is None:
            return TurnResult(action="lead_error", reply=INVALID_PHONE_REPLY)
        logger.info(
            "[lead] 聊天留资成功 leadId=%s channel=%s tail=%s conv=%s",
            result.lead.id,
            channel,
            mask_phone(phone)[-4:],
            conv_id,
        )
        return TurnResult(action="registered", reply=REGISTERED_REPLY)

    if DECLINE_PATTERN.match(stripped):
        pending = pending_phone_message(db, conv_id, channel, when)
        if pending is None:
            return TurnResult()
        pending.phone_e164 = None
        db.commit()
        logger.info("[lead] 用户拒绝使用号码 channel=%s conv=%s", channel, conv_id)
        return TurnResult(action="declined", reply=DECLINED_REPLY)

    phone = detect_phone(text)
    if phone:
        tail = phone[-4:]
        logger.info("[lead] 识别到号码待确认 channel=%s tail=%s conv=%s", channel, tail, conv_id)
        return TurnResult(action="prompt", reply=CONSENT_PROMPT.format(tail=tail), phone=phone)

    return TurnResult()

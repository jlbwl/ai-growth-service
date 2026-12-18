"""对话内身份验证：先验证手机号，再只查本人佣金/结算。

为什么必须新增这一层：
- 企微客服只给 `external_userid`，与 promo 的 `user_id` 没有任何映射；
- 佣金/结算属于个人账户信息，不能凭"用户说是他"就查，也不能猜、不能报价；
- 因此走「手机号 + 短信验证码」验证，通过后建立 `渠道用户 → promo_user_id` 绑定，
  后续只按绑定里的 userId 查本人数据。

边界（与需求逐条对应）：
- 只查本人：查询只接受绑定里的 promo_user_id，聊天文本里任何 id 都不参与查询；
- 不落明文手机号：号码只短暂挂在 `messages.phone_e164`，验证成功/超时/放弃即清空；
  本模块只写后四位与 `phone_message_id`；
- 只走 promo 内部接口：短信发送/校验、佣金摘要都在 promo 侧完成（HMAC + 回环守卫），
  growth 不持有短信密钥，也不直连 promo 数据库；
- 未验证一律不查：没有 active 绑定就只引导验证或指路「我的-结算」；
- 输出仍过校验：本人数据用 `ai_guard.check_self_data_output`（保留数字白名单与
  除"佣金/金额"外的全部黑名单），模板固定、不外推、不预测。

状态机（`identity_challenges.status`）：
    awaiting_phone → awaiting_code → verified
                              ↘ not_registered / expired / superseded
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Deque, Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import (
    IdentityBinding,
    IdentityBindingEvent,
    IdentityChallenge,
    Message,
)
from app.services.ai_guard import check_self_data_output, role_account_denied_reply
from app.services.lead_capture import detect_phone
from app.services.promo_client import PromoClient, PromoError

logger = get_logger(__name__)

SCENE = "identity_verify"
SOURCE_CHAT_VERIFY = "chat_verify"
CODE_STORE_TEXT = "【验证码已隐藏】"

VERIFY_PROMPT = (
    "佣金和结算属于个人账户信息，我需要先验证一下你的身份才能查。"
    "请发送你注册时用的 11 位手机号；号码只用于本次验证，消息里会自动打码。"
)
ASK_PHONE_AGAIN = "请发送你注册时用的 11 位手机号，我才能发验证码。"
INVALID_PHONE = "这个号码好像不太对，请发送 11 位手机号（例如 138 开头的那串）。"
SEND_OK = (
    "收到，尾号 {tail}。验证码已发送到这个号码，请把收到的 6 位数字验证码发给我；"
    "验证码 {minutes} 分钟内有效，请勿转发给他人。"
)
SEND_RATE_LIMITED = "验证码发送太频繁了，请稍后再试。"
SEND_FAILED = "验证码发送失败，请稍后再试。"
CODE_INVALID = "验证码不对或已经过期，请再试一次；没收到可以回复「重新发送」。"
TOO_MANY_ATTEMPTS = "验证码错误次数太多，这次验证已作废。请重新发送手机号发起验证。"
EXPIRED_REPLY = "这次验证已经超时了。请重新发送手机号，我再发一次验证码。"
VERIFY_FAILED = "验证服务暂时不可用，请稍后再试。"
NOT_REGISTERED = (
    "这个号码还没有注册账号。你可以先在用户端用该手机号注册，再回来查佣金和结算；"
    "注册、交单这些问题我也可以先帮你解答。"
)
UNBOUND_OK = "已解除身份绑定。下次查询佣金或结算时，需要重新验证手机号。"
REVERIFY_PROMPT = "好的，请发送要验证的手机号；验证通过后会绑定到这个号码对应的账号。"
QUERY_RATE_LIMITED = "查询有点频繁，请稍后再试。"
QUERY_NOT_FOUND = "没有查到这个账号的记录。你可以在用户端「我的-结算」查看，或联系人工核对。"
QUERY_UNAVAILABLE = "数据暂时查不到，请稍后再试；也可以在用户端「我的-结算」查看完整记录。"
QUERY_SAFE_FALLBACK = (
    "身份已经验证，但这次数据没有通过展示校验。你可以在用户端「我的-结算」查看完整记录。"
)

# AiTrace.guard_stage 只有 24 字符：动作名映射成短阶段，避免截断后无法区分。
STAGE_BY_ACTION = {
    "prompt_phone": "identity_verify",
    "send_code": "identity_code_sent",
    "send_rate_limited": "identity_send_limited",
    "send_failed": "identity_send_failed",
    "invalid_phone": "identity_phone_invalid",
    "code_invalid": "identity_code_invalid",
    "expired": "identity_expired",
    "too_many_attempts": "identity_too_many",
    "verify_rate_limited": "identity_verify_limited",
    "verify_failed": "identity_verify_failed",
    "not_registered": "identity_not_registered",
    "unbind": "identity_unbound",
    "query_ok": "identity_query_ok",
    "query_rate_limited": "identity_query_limited",
    "query_not_found": "identity_query_not_found",
    "query_unavailable": "identity_query_down",
    "query_output_invalid": "identity_query_blocked",
    "role_denied": "identity_role_denied",
}

_STATUS_TEXT = {
    "pending": "待审核",
    "approved": "已通过",
    "pending_payment": "待发放",
    "settled": "已发放",
    "rejected": "已驳回",
}

# 查询意图必须自指且不涉及规则/时效：后者仍交给输入拦截，绝不在这里回答。
_TOPIC = r"(佣金|结算|收益|提成|返点|收入|做单记录|交单记录)"
_QUERY_INTENT = re.compile(
    rf"(我的|我这边|本人|查我|给我查|帮我查|我这个号).{{0,8}}{_TOPIC}"
    rf"|{_TOPIC}.{{0,6}}(明细|记录|情况|汇总|清单)"
    r"|(查|查询|看一下|看看|看下).{0,6}(佣金|结算|收益|提成|返点)"
    r"|我.{0,6}(赚了|挣了|赚多少|挣多少)"
)
# 规则/比例/时效类问题不进入验证流程：仍在 ai_guard 的输入拦截里回固定话术。
_POLICY = re.compile(
    r"比例|单价|分成|抽成|怎么算|如何计算|怎么结算|规则|政策|标准|多久|几天|几天到|"
    r"什么时候|时效|到账|到帐|打款|几点|每单|一单"
)
_UNBIND = re.compile(r"^(解除绑定|解绑|换号|更换手机号|换个号查)[吧啊呀哈哦。！!，,\s]*$")
_REVERIFY = re.compile(r"^(重新验证|重新绑定)[吧啊呀哈哦。！!，,\s]*$")
_RESEND = re.compile(r"^(重新发送|重发|再发一次|再发|没收到|收不到|发送验证码)[吧啊呀哈。!！，,\s]*$")
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")

# 发码频控：进程内滑动窗口（与 ai_chat 的限流同一部署假设：单实例）。
# promo 侧另有同号 1/分、5/天与来源 IP 20/天，这里挡的是"同一渠道用户反复点发送"。
_send_lock = threading.Lock()
_sent_at: Dict[str, Deque[float]] = {}


@dataclass
class TurnResult:
    """action=none 表示不是身份验证相关的一轮，交回正常答疑流程。"""

    action: str = "none"
    reply: str = ""
    # 仅手机号这一轮返回：原值只挂到那条入站消息的 phone_e164 上
    phone: str = ""
    # 手机号这一轮建/复用的挑战 id；answer_question 落库后回填 phone_message_id
    challenge_id: str = ""
    # 验证码这一轮：不把用户输入的验证码原文落库
    store_text: str = ""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def _ttl_seconds() -> int:
    ttl = int(get_settings().identity_challenge_ttl_seconds or 0)
    return ttl if ttl > 0 else 1800


def _max_attempts() -> int:
    value = int(get_settings().identity_code_max_attempts or 0)
    return value if value > 0 else 5


def _recent_limit() -> int:
    value = int(get_settings().identity_query_recent_limit or 0)
    return min(5, max(1, value if value > 0 else 3))


def binding_uid(channel: str, channel_user_id: str, conversation_id: str) -> str:
    """绑定键：企微 external_userid / 站内 visitorId；两者都没有才回落会话 id。"""
    value = (channel_user_id or "").strip()
    if value:
        return value[:128]
    return f"conv:{conversation_id}"[:128]


def channel_user_key(channel: str, uid: str) -> str:
    """大小写敏感的身份键：库默认 utf8mb4_unicode_ci，不能拿原文做唯一/等值查找。"""
    return hashlib.sha256(f"{channel}\x00{uid}".encode()).hexdigest()


def _source_ip(channel: str, uid: str) -> str:
    """给 promo 的频控维度：不能用回环 127.0.0.1 当所有人共用的 IP 桶。"""
    return f"{channel}:{uid}"[:64]


def _request_id(channel: str, uid: str) -> str:
    return f"idv:{channel}:{int(time.time())}:{uuid.uuid4().hex[:8]}"[:64]


def get_active_binding(
    db: Session, channel: str, channel_user_id: str
) -> Optional[IdentityBinding]:
    return (
        db.query(IdentityBinding)
        .filter(
            IdentityBinding.channel == channel,
            IdentityBinding.channel_user_key == channel_user_key(channel, channel_user_id),
            IdentityBinding.status == "active",
        )
        .order_by(IdentityBinding.updated_at.desc())
        .first()
    )


def attach_phone_message(db: Session, challenge_id: str, message_id: str) -> None:
    """把"手机号那条入站消息"挂到挑战上；号码明文只在消息行上。

    不在这里 commit：调用方（answer_question）还要写消息与 trace，统一提交。
    """
    challenge = db.get(IdentityChallenge, challenge_id)
    if challenge is None:
        return
    challenge.phone_message_id = message_id


def _clear_phone(db: Session, challenge: IdentityChallenge) -> None:
    if not challenge.phone_message_id:
        return
    message = db.get(Message, challenge.phone_message_id)
    if message is not None and message.phone_e164:
        message.phone_e164 = None


def _phone_of(db: Session, challenge: IdentityChallenge) -> str:
    if not challenge.phone_message_id:
        return ""
    message = db.get(Message, challenge.phone_message_id)
    return (message.phone_e164 or "") if message is not None else ""


def _latest_challenge(
    db: Session, channel: str, uid: str, when: datetime
) -> Tuple[Optional[IdentityChallenge], bool]:
    challenge = (
        db.query(IdentityChallenge)
        .filter(
            IdentityChallenge.channel == channel,
            IdentityChallenge.channel_user_key == channel_user_key(channel, uid),
            IdentityChallenge.status.in_(("awaiting_phone", "awaiting_code")),
        )
        .order_by(IdentityChallenge.created_at.desc(), IdentityChallenge.id.desc())
        .first()
    )
    if challenge is None:
        return None, False
    if challenge.expires_at <= when:
        challenge.status = "expired"
        _clear_phone(db, challenge)
        db.commit()
        logger.info("[identity] 挑战超时 channel=%s challenge=%s", channel, challenge.id)
        return challenge, True
    return challenge, False


def _start_challenge(
    db: Session, channel: str, uid: str, conversation_id: str, when: datetime
) -> IdentityChallenge:
    previous = (
        db.query(IdentityChallenge)
        .filter(
            IdentityChallenge.channel == channel,
            IdentityChallenge.channel_user_key == channel_user_key(channel, uid),
            IdentityChallenge.status.in_(("awaiting_phone", "awaiting_code")),
        )
        .all()
    )
    for row in previous:
        row.status = "superseded"
        _clear_phone(db, row)
    challenge = IdentityChallenge(
        id=_new_id("idv"),
        channel=channel,
        channel_user_id=uid,
        channel_user_key=channel_user_key(channel, uid),
        conversation_id=conversation_id[:48],
        status="awaiting_phone",
        attempts=0,
        send_count=0,
        expires_at=when + timedelta(seconds=_ttl_seconds()),
        created_at=when,
        updated_at=when,
    )
    db.add(challenge)
    db.commit()
    return challenge


def _abandon(db: Session, challenge: IdentityChallenge, status: str = "superseded") -> None:
    challenge.status = status
    _clear_phone(db, challenge)
    db.commit()


def _can_send(uid: str, now: float) -> bool:
    settings = get_settings()
    per_hour = int(settings.identity_sends_per_hour or 0)
    resend = int(settings.identity_resend_seconds or 0)
    with _send_lock:
        bucket = _sent_at.setdefault(uid, deque())
        while bucket and bucket[0] < now - 3600:
            bucket.popleft()
        if per_hour > 0 and len(bucket) >= per_hour:
            return False
        if resend > 0 and bucket and now - bucket[-1] < resend:
            return False
    return True


def _mark_sent(uid: str, now: float) -> None:
    with _send_lock:
        _sent_at.setdefault(uid, deque()).append(now)


def reset_limiter() -> None:
    """测试用：清空发码计数，避免用例之间互相污染。"""
    with _send_lock:
        _sent_at.clear()


_promo_factory = PromoClient


def _send_code(
    db: Session, challenge: IdentityChallenge, phone: str, *, channel: str, uid: str, when: datetime
) -> TurnResult:
    # 频控键必须带渠道：同一串标识在企微与站内是两个独立身份，不能互相吃掉额度
    rate_key = f"{channel}:{uid}"
    if not _can_send(rate_key, time.monotonic()):
        return TurnResult(action="send_rate_limited", reply=SEND_RATE_LIMITED)
    try:
        _promo_factory().send_sms_code(
            phone, SCENE, _request_id(channel, uid), source_ip=_source_ip(channel, uid)
        )
    except PromoError as exc:
        if exc.status_code == 429 or exc.code == 6008:
            return TurnResult(action="send_rate_limited", reply=SEND_RATE_LIMITED)
        if exc.code == 2004:
            return TurnResult(action="invalid_phone", reply=INVALID_PHONE)
        logger.warning(
            "[identity] 发码失败 channel=%s status=%s code=%s",
            channel,
            exc.status_code,
            exc.code,
        )
        return TurnResult(action="send_failed", reply=SEND_FAILED)

    _mark_sent(rate_key, time.monotonic())
    challenge.status = "awaiting_code"
    challenge.phone_tail = phone[-4:]
    challenge.send_count += 1
    challenge.last_sent_at = when
    challenge.expires_at = when + timedelta(seconds=_ttl_seconds())
    db.commit()
    return TurnResult(
        action="send_code",
        reply=SEND_OK.format(tail=phone[-4:], minutes=5),
        phone=phone,
        challenge_id=challenge.id,
    )


def _upsert_binding(
    db: Session,
    *,
    channel: str,
    uid: str,
    promo_user_id: str,
    phone_tail: str,
    when: datetime,
) -> IdentityBinding:
    binding = (
        db.query(IdentityBinding)
        .filter(
            IdentityBinding.channel == channel,
            IdentityBinding.channel_user_key == channel_user_key(channel, uid),
        )
        .first()
    )
    if binding is None:
        binding = IdentityBinding(
            id=_new_id("idb"),
            channel=channel,
            channel_user_id=uid,
            channel_user_key=channel_user_key(channel, uid),
            promo_user_id=promo_user_id,
            phone_tail=phone_tail,
            status="active",
            verified_at=when,
            source=SOURCE_CHAT_VERIFY,
            created_at=when,
            updated_at=when,
        )
        db.add(binding)
        db.flush()
        action = "bind"
        old_user_id: Optional[str] = None
    else:
        old_user_id = binding.promo_user_id
        same = old_user_id == promo_user_id and binding.status == "active"
        action = "verify" if same else "rebind"
        binding.promo_user_id = promo_user_id
        binding.phone_tail = phone_tail
        binding.status = "active"
        binding.verified_at = when
        binding.unbound_at = None
        binding.updated_at = when
    db.add(
        IdentityBindingEvent(
            id=_new_id("idbe"),
            binding_id=binding.id,
            channel=channel,
            channel_user_id=uid,
            action=action,
            old_promo_user_id=old_user_id,
            new_promo_user_id=promo_user_id,
            phone_tail=phone_tail,
            source=channel,
            created_at=when,
        )
    )
    db.commit()
    return binding


def _unbind_binding(db: Session, binding: IdentityBinding, when: datetime) -> None:
    binding.status = "unbound"
    binding.unbound_at = when
    binding.updated_at = when
    db.add(
        IdentityBindingEvent(
            id=_new_id("idbe"),
            binding_id=binding.id,
            channel=binding.channel,
            channel_user_id=binding.channel_user_id,
            action="unbind",
            old_promo_user_id=binding.promo_user_id,
            new_promo_user_id=None,
            phone_tail=binding.phone_tail,
            source=binding.channel,
            created_at=when,
        )
    )
    db.commit()


def _int(value: object) -> int:
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _fmt_money(value: object) -> str:
    try:
        return f"{float(value):.2f}"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "0.00"


def _render_summary(data: Dict[str, object], phone_tail: str) -> str:
    stats = data.get("stats")
    stats = stats if isinstance(stats, dict) else {}
    recent = data.get("recent")
    rows = [row for row in recent if isinstance(row, dict)] if isinstance(recent, list) else []
    lines = [f"尾号 {phone_tail} 的佣金与结算记录："]
    lines.append(
        "累计 {total} 单：待审核 {pending}，已通过 {approved}，待发放 {pending_payment}，"
        "已发放 {settled}，已驳回 {rejected}。".format(
            total=_int(stats.get("total")),
            pending=_int(stats.get("pending")),
            approved=_int(stats.get("approved")),
            pending_payment=_int(stats.get("pendingPayment")),
            settled=_int(stats.get("settled")),
            rejected=_int(stats.get("rejected")),
        )
    )
    lines.append(f"累计佣金（已发放）：{_fmt_money(stats.get('settledAmount'))} 元。")
    if rows:
        lines.append("最近记录：")
        for row in rows[:_recent_limit()]:
            name = str(row.get("productName") or "")[:14]
            status = _STATUS_TEXT.get(str(row.get("status") or ""), "处理中")
            day = str(row.get("createdDate") or "")[:10]
            lines.append(f"- {day} {name} {_fmt_money(row.get('amount'))} 元（{status}）")
    else:
        lines.append("暂时没有做单记录。")
    lines.append("以上是你账户里已经发生的记录，完整明细可在用户端「我的-结算」查看。")
    return "\n".join(lines)


def _allowed_numbers(data: Dict[str, object], phone_tail: str) -> set[str]:
    """数字白名单：只允许 promo 返回的计数、金额、日期与手机号后四位。"""
    stats = data.get("stats")
    stats = stats if isinstance(stats, dict) else {}
    recent = data.get("recent")
    rows = [row for row in recent if isinstance(row, dict)] if isinstance(recent, list) else []
    allowed = {phone_tail}
    for key in ("total", "pending", "approved", "pendingPayment", "settled", "rejected"):
        allowed.add(str(_int(stats.get(key))))
    allowed.add(_fmt_money(stats.get("settledAmount")))
    for row in rows[:_recent_limit()]:
        allowed.add(_fmt_money(row.get("amount")))
        allowed.update(_NUMBER.findall(str(row.get("createdDate") or "")))
    return allowed


def _query_binding(
    db: Session, binding: IdentityBinding, *, channel: str, uid: str
) -> TurnResult:
    limit = _recent_limit()
    try:
        data = _promo_factory().fetch_commission_summary(
            binding.promo_user_id,
            limit=limit,
            channel=channel,
            channel_user_id=uid,
        )
    except PromoError as exc:
        if exc.status_code == 429 or exc.code == 6008:
            return TurnResult(action="query_rate_limited", reply=QUERY_RATE_LIMITED)
        if exc.status_code == 404 or exc.code == 6009:
            return TurnResult(action="query_not_found", reply=QUERY_NOT_FOUND)
        logger.warning(
            "[identity] 佣金查询失败 channel=%s status=%s code=%s",
            channel,
            exc.status_code,
            exc.code,
        )
        return TurnResult(action="query_unavailable", reply=QUERY_UNAVAILABLE)

    reply = _render_summary(data, binding.phone_tail)
    verdict = check_self_data_output(reply, _allowed_numbers(data, binding.phone_tail))
    if not verdict.ok:
        logger.warning("[identity] 查询结果未通过输出校验 reason=%s", verdict.reason)
        return TurnResult(action="query_output_invalid", reply=QUERY_SAFE_FALLBACK)
    return TurnResult(action="query_ok", reply=reply)


def _verify_code(
    db: Session,
    challenge: IdentityChallenge,
    code: str,
    *,
    channel: str,
    uid: str,
    when: datetime,
) -> TurnResult:
    phone = _phone_of(db, challenge)
    if not phone:
        _abandon(db, challenge, "expired")
        return TurnResult(action="expired", reply=EXPIRED_REPLY, store_text=CODE_STORE_TEXT)

    try:
        data = _promo_factory().verify_sms_code(phone, code, SCENE)
    except PromoError as exc:
        if exc.code == 2005 or exc.status_code == 400:
            challenge.attempts += 1
            if challenge.attempts >= _max_attempts():
                _abandon(db, challenge)
                logger.info("[identity] 验证码错误次数超限 channel=%s", channel)
                return TurnResult(
                    action="too_many_attempts",
                    reply=TOO_MANY_ATTEMPTS,
                    store_text=CODE_STORE_TEXT,
                )
            db.commit()
            return TurnResult(action="code_invalid", reply=CODE_INVALID, store_text=CODE_STORE_TEXT)
        if exc.status_code == 429 or exc.code == 6008:
            return TurnResult(
                action="verify_rate_limited", reply=SEND_RATE_LIMITED, store_text=CODE_STORE_TEXT
            )
        logger.warning(
            "[identity] 验证码校验失败 channel=%s status=%s code=%s",
            channel,
            exc.status_code,
            exc.code,
        )
        return TurnResult(action="verify_failed", reply=VERIFY_FAILED, store_text=CODE_STORE_TEXT)

    if not data.get("verified"):
        challenge.attempts += 1
        db.commit()
        return TurnResult(action="code_invalid", reply=CODE_INVALID, store_text=CODE_STORE_TEXT)

    if not data.get("registered") or not data.get("userId"):
        challenge.status = "not_registered"
        _clear_phone(db, challenge)
        db.commit()
        return TurnResult(
            action="not_registered", reply=NOT_REGISTERED, store_text=CODE_STORE_TEXT
        )

    promo_user_id = str(data.get("userId"))
    challenge.attempts = 0
    challenge.status = "verified"
    binding = _upsert_binding(
        db,
        channel=channel,
        uid=uid,
        promo_user_id=promo_user_id,
        phone_tail=phone[-4:],
        when=when,
    )
    _clear_phone(db, challenge)
    db.commit()
    logger.info("[identity] 验证通过 channel=%s binding=%s", channel, binding.id)
    # 通过后直接回答本人数据；查询失败也已经绑定，下一次问可以直接查。
    # 这一轮的入站正文仍是验证码，落库时统一替换为固定占位，不保存原文。
    result = _query_binding(db, binding, channel=channel, uid=uid)
    result.store_text = CODE_STORE_TEXT
    return result


def is_self_query(text: str) -> bool:
    value = (text or "").strip()
    if not value or len(value) > 80:
        return False
    if _POLICY.search(value):
        return False
    return bool(_QUERY_INTENT.search(value))


def handle_turn(
    db: Session,
    *,
    conversation_id: str,
    channel: str,
    channel_user_id: str,
    text: str,
    when: datetime,
    allow_self_data: bool = True,
) -> TurnResult:
    """处理身份验证相关的一轮。

    `allow_self_data=False`（入驻咨询账号）：佣金/结算属于账户数据，这个账号既不查也不
    引导验证——直接固定拒绝 + 转人工，也不把客户引到另一个客服账号。
    """
    uid = binding_uid(channel, channel_user_id, conversation_id)
    value = (text or "").strip()
    binding = get_active_binding(db, channel, uid)
    challenge, expired = _latest_challenge(db, channel, uid, when)

    if not allow_self_data and (
        is_self_query(value) or _UNBIND.match(value) or _REVERIFY.match(value)
    ):
        logger.info("[identity] 本账号不提供账户数据查询 channel=%s", channel)
        return TurnResult(action="role_denied", reply=role_account_denied_reply(channel))

    if _UNBIND.match(value):
        if binding is not None:
            _unbind_binding(db, binding, when)
            _start_challenge(db, channel, uid, conversation_id, when)
            logger.info("[identity] 用户解绑 channel=%s binding=%s", channel, binding.id)
            return TurnResult(action="unbind", reply=UNBOUND_OK)
        _start_challenge(db, channel, uid, conversation_id, when)
        return TurnResult(action="prompt_phone", reply=VERIFY_PROMPT)

    if _REVERIFY.match(value):
        # 不清旧绑定：验证失败时原绑定仍可用；验证到同一账号是幂等，换号则覆盖并审计
        _start_challenge(db, channel, uid, conversation_id, when)
        return TurnResult(action="prompt_phone", reply=REVERIFY_PROMPT)

    code_match = _CODE.search(value)
    code = code_match.group(1) if code_match else ""

    if challenge is not None and expired:
        if code or detect_phone(value) or _RESEND.match(value):
            return TurnResult(
                action="expired",
                reply=EXPIRED_REPLY,
                store_text=CODE_STORE_TEXT if code else "",
            )

    if challenge is not None and challenge.status == "awaiting_code":
        if code:
            return _verify_code(db, challenge, code, channel=channel, uid=uid, when=when)
        if _RESEND.match(value):
            phone = _phone_of(db, challenge)
            if not phone:
                _abandon(db, challenge, "expired")
                return TurnResult(action="expired", reply=EXPIRED_REPLY)
            return _send_code(db, challenge, phone, channel=channel, uid=uid, when=when)
        # 等待验证码时又发来一个新号码：视为换号，直接给新号码发码
        phone = detect_phone(value)
        if phone:
            return _send_code(db, challenge, phone, channel=channel, uid=uid, when=when)

    if is_self_query(value):
        if binding is not None:
            return _query_binding(db, binding, channel=channel, uid=uid)
        _start_challenge(db, channel, uid, conversation_id, when)
        return TurnResult(action="prompt_phone", reply=VERIFY_PROMPT)

    if challenge is not None and challenge.status == "awaiting_phone":
        phone = detect_phone(value)
        if phone:
            return _send_code(db, challenge, phone, channel=channel, uid=uid, when=when)
        if _RESEND.match(value) or code:
            return TurnResult(action="prompt_phone", reply=ASK_PHONE_AGAIN)

    return TurnResult()

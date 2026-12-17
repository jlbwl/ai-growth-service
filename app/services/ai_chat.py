"""站内 AI 答疑编排：四层防线 + 落库 + 可追溯 trace。

一次问答的固定顺序（顺序本身是防线，不可调换）：

1. 限流（会话 + IP + 全站日闸）→ 超限直接 429，不进知识库、不进模型；
2. 输入规则（越界/注入）→ 命中就**不进模型**，回固定话术 + 打标 + 转人工；
3. 知识库检索 → 无命中/低置信 → 兜底话术 + 转人工；
4. System Prompt 硬约束 + 模型作答（仅当 LLM_ENABLED 且有密钥）；
5. 输出后置校验 → 关键词/正则黑名单 + 数字白名单，任一命中整段替换为兜底；
6. 落库：会话、双向消息、trace、人工任务；日志只出现 trace/阶段/知识 id/耗时。

演示模式（LLM_ENABLED=false 或缺密钥）：**不调用模型、不拼知识库正文**，只回固定话术
并给转人工入口——不能凭猜测作答，也不能把知识库正文当成"AI 的回答"绕开校验。
"""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, List, Optional

from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.errors import InvalidPayload, RateLimited
from app.core.logging import get_logger, mask_phone
from app.db.models import AiTrace, Conversation, HumanTask, Message
from app.services import ai_guard, identity_verify, kb, kb_store, lead_capture
from app.services.conversation_state import reset_conversation_to_ai
from app.services.llm_client import (
    KF_PERSONA_ONBOARDING,
    KF_PERSONA_SERVICE,
    REFERRAL_TO_ONBOARDING,
    REFERRAL_TO_SERVICE,
    ChatModel,
    LLMError,
    build_user_prompt,
    kf_persona,
    resolve_system_prompt,
)
from app.services.rate_limit import Decision, Limits, RateLimiter

logger = get_logger(__name__)

CHANNEL = "web"
MAX_QUESTION_CHARS = 300
# 带上最近 5 轮（10 条）历史：太少接不住"好的""继续"，太多会白烧 token。
MAX_HISTORY_TURNS = 5
MAX_HISTORY_CHARS = 500

# 首屏快捷问题：与知识库域一一对应，让用户第一眼就知道"能问什么"
QUICK_QUESTIONS = (
    "怎么注册入驻？",
    "怎么交单？",
    "被驳回怎么办？",
    "要准备哪些材料？",
    "审核要多久？",
    "怎么转人工？",
)

GREETING_LIVE = "你好，我是入驻流程答疑助手。可以问我注册、交单、收单、驳回、材料、审核进度这些流程问题。"
GREETING_DEMO = "AI 答疑暂未开启，暂时无法回答流程问题；你可以在页面表单留个手机号，我们会安排人工联系你。"

# 转人工意图：命中即视为需要人工介入（仍用知识库文案回复，但同时落 human_tasks 并转企微人工）
# 只收"明确要人"的词，避免"退款流程是什么"这类流程问答被误判——那几个词只在无召回时自然兜底。
HANDOFF_KEYWORDS = (
    "转人工",
    "人工客服",
    "找人工",
    "我要人工",
    "投诉",
    "退款",
    "找你们负责人",
)

_CN_MOBILE = re.compile(r"1[3-9]\d{9}")

# ---------------------------------------------------------------- 微信客服跨账号边界
# System Prompt 只是软约束：一旦知识库能召回，模型就会直接回答另一个账号的业务
# （线上实测「金卢比网络客服」会给出完整的注册流程），所以要在检索/模型之前再做一次
# 确定性引流。只收各自 System Prompt 里已写明要外转的窄问法，避免误伤本账号业务。
_KF_REFERRAL_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        KF_PERSONA_ONBOARDING,
        re.compile(
            r"做单.{0,4}(技巧|方法|思路|攻略|流程)"
            r"|(交单|提交|上传).{0,2}(报错|失败|错误|不成功)"
            r"|限三|不限三|三方(产品|单)"
            r"|产品(规则|要求|政策)"
            r"|结算(明细|记录|单号)"
        ),
        REFERRAL_TO_SERVICE,
    ),
    (
        KF_PERSONA_SERVICE,
        re.compile(
            r"(怎么|如何|怎样|想|要)(注册|入驻)"
            r"|(注册|入驻).{0,2}(准备|材料|流程|步骤|条件|要求|资质|入口)"
            r"|新用户.{0,4}(注册|入驻)"
        ),
        REFERRAL_TO_ONBOARDING,
    ),
)


def cross_account_referral(channel: str, open_kfid: str, text: str) -> str:
    """微信客服双账号的跨域问法 → 固定引流话术；站内与未命中返回空串。

    命中后不检索、不调模型、不转人工：这一步只负责把用户导到对的客服账号。
    """
    if channel != "wecom_kf":
        return ""
    persona = kf_persona(open_kfid)
    value = (text or "").strip()
    for rule_persona, pattern, reply in _KF_REFERRAL_RULES:
        if rule_persona == persona and pattern.search(value):
            return reply
    return ""


def redact_user_text(text: str, limit: int = 500) -> str:
    """落库/落 trace 前先给手机号打码：业务库不存明文手机号是本项目的硬约束。"""
    masked = _CN_MOBILE.sub(lambda m: mask_phone(m.group(0)), text or "")
    return masked[:limit]


def new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


@dataclass
class ChatResult:
    conversation_id: str
    trace_id: str
    reply: str
    kb_ids: List[str] = field(default_factory=list)
    handoff: bool = False
    mode: str = "demo"
    kb_version: str = ""
    guard_stage: str = "ok"
    blocked_reason: str = ""
    latency_ms: int = 0
    top_score: float = 0.0


def _limiter() -> RateLimiter:
    return _default_limiter


def build_limiter() -> RateLimiter:
    s = get_settings()
    return RateLimiter(
        conversation=Limits(s.ai_rl_conv_per_min, s.ai_rl_conv_per_hour, s.ai_rl_conv_per_day),
        ip=Limits(s.ai_rl_ip_per_min, s.ai_rl_ip_per_hour, s.ai_rl_ip_per_day),
        global_daily=s.ai_daily_query_cap,
    )


_default_limiter = build_limiter()


def reset_limiter() -> None:
    """测试用：清空计数并重建（配置可能被 monkeypatch 过）。"""
    global _default_limiter
    _default_limiter = build_limiter()


def get_rate_limiter() -> RateLimiter:
    return _limiter()


def ip_hash(client_ip: str) -> str:
    return hashlib.sha256((client_ip or "").encode("utf-8")).hexdigest()[:32]


def _touch_conversation(
    db: Session,
    conversation_id: str,
    campaign_id: str,
    client_ip: str,
    handoff: bool,
    when,
    channel: str = CHANNEL,
    channel_user_id: str = "",
) -> Conversation:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        conv = Conversation(
            id=conversation_id,
            channel=channel,
            channel_user_id=(channel_user_id or None),
            campaign_id=(campaign_id or "")[:64],
            status="open",
            client_ip_hash=ip_hash(client_ip),
            created_at=when,
        )
        db.add(conv)
    elif channel_user_id and not conv.channel_user_id:
        conv.channel_user_id = channel_user_id
    conv.last_message_at = when
    if handoff and conv.handoff_at is None:
        conv.handoff_at = when
        conv.status = "handoff"
    return conv


def _store_message(
    db: Session,
    conversation_id: str,
    direction: str,
    content: str,
    trace_id: str,
    when,
    channel: str = CHANNEL,
) -> Message:
    message = Message(
        id=new_id("msg"),
        conversation_id=conversation_id,
        channel=channel,
        direction=direction,
        provider_msg_id=f"{channel}:{direction}:{uuid.uuid4().hex}",
        content=content,
        occurred_at=when,
        trace_id=trace_id,
        created_at=when,
    )
    db.add(message)
    return message


def recent_history(
    db: Session, conv_id: str, channel: str, turns: int = MAX_HISTORY_TURNS
) -> List[tuple[str, str]]:
    """取同一会话最近 N 轮对话，按时间正序返回 [(role, content)]。

    只认本会话 + 本渠道：站内（web）与微信客服（wecom_kf）各取各的，
    同一个客户在两个渠道的上下文不能互相串。当前这条问题还没落库，不会被带进来。
    """
    rows = db.query(Message).filter(Message.conversation_id == conv_id, Message.channel == channel)
    conv = db.get(Conversation, conv_id)
    # 两道水位线取更严格的那个：
    # 1) 结束咨询/交还 AI 的 context_reset_at；
    # 2) 上下文 TTL——超过 CHAT_CONTEXT_TTL_SECONDS 没互动就视为新会话。
    cutoff: Optional[datetime] = None
    ttl = int(get_settings().chat_context_ttl_seconds or 0)
    if ttl > 0:
        cutoff = now_cn() - timedelta(seconds=ttl)
    if conv is not None and conv.context_reset_at is not None:
        cutoff = conv.context_reset_at if cutoff is None else max(cutoff, conv.context_reset_at)
    if cutoff is not None:
        # 严格大于：结束/TTL 分界那一轮本身的问答与分界时刻同一时间戳，必须一起排除
        rows = rows.filter(Message.occurred_at > cutoff)
    message_rows = (
        rows.order_by(
            Message.occurred_at.desc(),
            # 同一时刻存的问与答：倒序取时让 outbound 排在前面，反转后才是 user→assistant
            Message.direction.desc(),
            Message.created_at.desc(),
        )
        .limit(max(0, turns) * 2)
        .all()
    )
    history: List[tuple[str, str]] = []
    for row in reversed(message_rows):
        content = (row.content or "").strip()
        if not content:
            continue
        role = "user" if row.direction == "inbound" else "assistant"
        history.append((role, content[:MAX_HISTORY_CHARS]))
    return history


NO_MATCH_STAGES = ("no_recall", "low_confidence", "clarify")


def recent_no_match_count(db: Session, conv_id: str) -> int:
    """该会话最近连续几轮"没有有效匹配"。

    两级兜底靠它：第 1 次无匹配只反问引导；连续两次才转人工，
    避免用户一句话没说全就直接甩给人工。
    """
    rows = (
        db.query(AiTrace.guard_stage)
        .filter(AiTrace.conversation_id == conv_id)
        .order_by(AiTrace.created_at.desc(), AiTrace.trace_id.desc())
        .limit(3)
        .all()
    )
    count = 0
    for (stage,) in rows:
        if stage in NO_MATCH_STAGES:
            count += 1
        else:
            break
    return count


def answer_question(
    db: Session,
    *,
    question: str,
    conversation_id: str = "",
    campaign_id: str = "",
    client_ip: str = "",
    model: Optional[ChatModel] = None,
    limiter: Optional[RateLimiter] = None,
    channel: str = CHANNEL,
    channel_user_id: str = "",
    open_kfid: str = "",
) -> ChatResult:
    text = (question or "").strip()
    if not text:
        raise InvalidPayload("请输入问题")
    if len(text) > MAX_QUESTION_CHARS:
        raise InvalidPayload(f"问题太长了，请控制在 {MAX_QUESTION_CHARS} 字以内")

    settings = get_settings()
    mode = settings.ai_mode
    conv_id = conversation_id.strip() or new_id("conv")
    # 会话 id 由前端持有：换网络/被猜到时不沿用别人的会话，避免把消息塞进他人上下文
    if conversation_id.strip():
        existing = db.get(Conversation, conv_id)
        if existing is not None and existing.client_ip_hash not in ("", ip_hash(client_ip)):
            conv_id = new_id("conv")

    # 身份绑定的"渠道用户标识"：站内是 visitorId，企微是 external_userid。
    # 会话上一旦已有该标识，就以会话为准——防止同一会话中途换一个 visitorId
    # 去读别人的绑定（会话本身已由 client_ip_hash 归属校验保护）。
    channel_user_key = channel_user_id
    conv_existing = db.get(Conversation, conv_id)
    if conv_existing is not None and conv_existing.channel_user_id:
        channel_user_key = conv_existing.channel_user_id

    limiter = limiter or _limiter()
    decision: Decision = limiter.hit(conv_id, client_ip)
    if not decision.allowed:
        logger.warning("[ai] 限流 scope=%s", decision.scope.split(":")[0] or decision.scope)
        raise RateLimited(decision.retry_after)

    started = time.monotonic()
    trace_id = new_id("tr")
    when = now_cn()
    kb_data = kb_store.load_published(db)

    reply = ""
    stage = "ok"
    reason = ""
    handoff = False
    kb_ids: List[str] = []
    top_score = 0.0
    model_name = ""

    # ---- 第 1 层：输入规则 ----
    # 身份验证放在输入拦截之前：手机号/验证码是流程输入，不能被敏感信息规则误拦；
    # "查本人佣金/结算"也要先过验证，才谈得上能不能答。
    identity_turn = identity_verify.handle_turn(
        db,
        conversation_id=conv_id,
        channel=channel,
        channel_user_id=channel_user_key,
        text=text,
        when=when,
    )
    question_redacted = identity_turn.store_text or redact_user_text(text, limit=200)
    # 留资识别放在输入拦截之前：用户直接甩一串号码，既不该被当成注入，也不该进模型
    # 身份验证轮到手机号/验证码时不再走留资，避免同一条消息被两套流程同时消费。
    lead_turn = (
        lead_capture.TurnResult()
        if identity_turn.action != "none"
        else lead_capture.handle_turn(db, conv_id, channel, text, when)
    )
    verdict = ai_guard.scan_input(text)
    history = recent_history(db, conv_id, channel)
    # 纯问候/致谢/确认：**不论有没有历史**都回固定软话术，不交给模型——
    # 有历史时交给模型，它很容易顺着上下文编出"稍后会有专人联系您、发资料"这类
    # 无依据的服务承诺（线上真实出现过），而这类话对外就是承诺。
    soft_reply = (
        ai_guard.small_talk_reply(text) if (mode == "live" and model is not None) else ""
    )
    if identity_turn.action != "none":
        # ---- 身份验证：不检索知识库、不调模型，回复全部是固定话术/本人数据模板 ----
        stage = identity_verify.STAGE_BY_ACTION.get(identity_turn.action, "identity_other")
        reply = identity_turn.reply
    elif lead_turn.action != "none":
        # ---- 聊天内双确认留资：识别号码 / 同意 / 拒绝，都不检索知识库、不调模型 ----
        stage = f"lead_{lead_turn.action}"
        reply = lead_turn.reply
    elif verdict.blocked:
        stage = "input_blocked"
        reason = verdict.reason
        reply = ai_guard.block_reply(verdict.category)
        # 证件/银行卡/验证码不需要人工介入，硬拦即可，不落 human_tasks
        handoff = verdict.category != "sensitive_pii"
    elif soft_reply:
        # ---- 寒暄 / 致谢 / 确认：不检索知识库、不转人工，固定软话术也过输出校验 ----
        stage = "small_talk"
        checked = ai_guard.check_output(soft_reply, set())
        if checked.ok:
            reply = soft_reply
        else:
            stage = "output_invalid"
            reason = checked.reason
            reply = ai_guard.FALLBACK_REPLY
            handoff = True
    elif ai_guard.is_close_request(text):
        # ---- 客户明确要结束：回确认话术，清空上下文（不检索、不调模型、不转人工） ----
        stage = "closed"
        reply = ai_guard.CLOSE_REPLY
    elif (referral := cross_account_referral(channel, open_kfid, text)):
        # ---- 微信客服跨账号边界：固定引流话术，不检索、不调模型、不转人工 ----
        stage = "cross_referral"
        reason = "cross_account"
        reply = referral
    else:
        # 有上下文的指代/确认短句不当作独立问题：不检索知识库，直接交给模型结合历史。
        continuation = bool(history) and ai_guard.is_contextual_short(text)
        if continuation:
            ranked: List[Any] = []
            hits: List[Any] = []
        else:
            # 先检索：即便演示模式也要落"本可命中哪些条目"，方便后续灰度时评估召回
            ranked = kb.rank(text, kb_data)
            top_score = ranked[0].score if ranked else 0.0
            hits = kb.select_hits(ranked)
            kb_ids = kb.entry_ids(hits)

        if mode != "live" or model is None:
            # ---- 演示模式：不调模型、不拼知识库正文 ----
            stage = "demo"
            reason = "llm_disabled"
            reply = ai_guard.DEMO_REPLY
            handoff = True
        elif not continuation and not hits:
            # ---- 第 2 层：两级兜底 ----
            # 第 1 次无匹配：复述已召回片段标题（没有就只说引导）+ 反问补信息，不转人工；
            # 同一会话连续两轮仍无有效匹配：才走兜底话术 + 转人工。
            if recent_no_match_count(db, conv_id) == 0:
                stage = "clarify"
                reason = "ask_for_detail"
                # 只在"确实有比较可信的片段"时才复述它的标题，否则反而会把用户带偏
                hint = ranked[0].entry.title if ranked and ranked[0].score >= 0.5 else ""
                reply = ai_guard.clarify_reply(hint)
                handoff = False
            else:
                stage = "no_recall" if not ranked else "low_confidence"
                reason = stage
                reply = ai_guard.FALLBACK_REPLY
                handoff = True
        else:
            entries = [(hit.entry.id, hit.entry.title, hit.entry.body) for hit in hits]
            allowed = ai_guard.allowed_numbers(
                [f"{hit.entry.title}{hit.entry.body}" for hit in hits]
            )
            user_prompt = build_user_prompt(text, entries)
            if not entries:
                # 没有知识条目兜着，就必须收紧：只允许结合历史做口语化回应，
                # 不许讲具体流程、不许出现数字（数字白名单为空，输出校验会整段拦截）。
                user_prompt = (
                    "（本轮没有检索到知识条目：用户可能只是在回应上一轮对话。"
                    "请结合历史简短回应，不要讲具体流程细节，不要出现任何数字。"
                    "严禁承诺专人联系、发送资料、代办流程、保证审核通过或下款，"
                    "也不要描述我们这边会做什么。）\n\n" + user_prompt
                )
            # 只有真正发起模型调用才记录模型名：拦截/兜底的行 model 为空，便于统计"实际调用量"
            model_name = getattr(model, "name", "") or settings.llm_model
            # 人设按渠道 + open_kfid 选择：h5 单一人设，微信客服按客服账号分流
            system_prompt = resolve_system_prompt(channel, open_kfid)
            try:
                raw_answer = model.complete(system_prompt, user_prompt, history)
            except LLMError as exc:
                stage = "llm_error"
                reason = str(exc)[:64]
                reply = ai_guard.FALLBACK_REPLY
                handoff = True
            else:
                # ---- 第 3 层：输出后置校验 ----
                checked = ai_guard.check_output(raw_answer, allowed)
                if checked.ok:
                    reply = raw_answer.strip()
                    stage = "ok"
                else:
                    stage = "output_invalid"
                    reason = checked.reason
                    reply = ai_guard.FALLBACK_REPLY
                    handoff = True

    latency_ms = int((time.monotonic() - started) * 1000)

    # ---- 转人工意图：回复不变（仍用本次知识库答案），但标记 handoff 交人工 ----
    if not handoff and identity_turn.action == "none":
        matched = next((word for word in HANDOFF_KEYWORDS if word in text), "")
        if matched:
            handoff = True
            reason = f"handoff_keyword:{matched}"

    # ---- 第 4 层：落库（会话/消息/trace/人工任务）----
    conv = _touch_conversation(
        db, conv_id, campaign_id, client_ip, handoff, when, channel, channel_user_key
    )
    inbound_content = identity_turn.store_text or redact_user_text(text)
    inbound = _store_message(db, conv_id, "inbound", inbound_content, trace_id, when, channel)
    if identity_turn.phone:
        # 验证用号码：只挂在这一条入站消息上，验证成功/超时后立刻清空
        inbound.phone_e164 = identity_turn.phone
    elif lead_turn.action == "prompt" and lead_turn.phone:
        # 原值只挂在用户这条入站消息上（正文仍是掩码），同意后即清空
        inbound.phone_e164 = lead_turn.phone
    if identity_turn.challenge_id and identity_turn.phone:
        identity_verify.attach_phone_message(db, identity_turn.challenge_id, inbound.id)
    _store_message(db, conv_id, "outbound", reply, trace_id, when, channel)

    db.add(
        AiTrace(
            trace_id=trace_id,
            conversation_id=conv_id,
            message_id=inbound.id,
            question_redacted=question_redacted,
            kb_ids=kb_ids,
            kb_version=kb_data.version,
            top_score=top_score,
            guard_stage=stage,
            blocked_reason=reason,
            handoff=handoff,
            latency_ms=latency_ms,
            model=model_name,
            mode=mode,
            created_at=when,
        )
    )
    if handoff:
        db.add(
            HumanTask(
                id=new_id("task"),
                conversation_id=conv_id,
                trace_id=trace_id,
                reason=reason or stage,
                question_redacted=question_redacted,
                status="pending",
                created_at=when,
                updated_at=when,
            )
        )
    db.commit()

    if stage == "closed":
        # 站内没有外部状态机：走同一条重置路径（清上下文 + 回到 AI 初态）
        reset_conversation_to_ai(db, conv, None, reason="web_close_keyword", now=when)

    # 日志只记 trace 与判定结果：问题原文（可能含手机号）不进日志
    logger.info(
        "[ai] trace=%s conv=%s stage=%s reason=%s kb=%s handoff=%s ms=%d model=%s mode=%s",
        trace_id,
        conv_id,
        stage,
        reason,
        ",".join(kb_ids) or "-",
        handoff,
        latency_ms,
        model_name or "-",
        mode,
    )
    return ChatResult(
        conversation_id=conv.id,
        trace_id=trace_id,
        reply=reply,
        kb_ids=kb_ids,
        handoff=handoff,
        mode=mode,
        kb_version=kb_data.version,
        guard_stage=stage,
        blocked_reason=reason,
        latency_ms=latency_ms,
        top_score=top_score,
    )

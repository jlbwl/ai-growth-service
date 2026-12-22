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
from typing import Any, Callable, List, Optional

from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.errors import InvalidPayload, RateLimited
from app.core.logging import get_logger, mask_phone
from app.db.models import AiTrace, Conversation, HumanTask, Message
from app.services import ai_guard, identity_verify, kb, kb_store, lead_capture, persona_router
from app.services.conversation_state import reset_conversation_to_ai
from app.services.embeddings import EmbeddingError
from app.services.llm_client import (
    KF_PERSONA_ONBOARDING,
    KF_PERSONA_SERVICE,
    ChatModel,
    Completion,
    LLMError,
    StreamingChatModel,
    build_user_prompt,
    kf_persona,
    resolve_system_prompt,
)
from app.services.rate_limit import Decision, Limits, RateLimiter

logger = get_logger(__name__)

CHANNEL = "web"
CHANNEL_KF = "wecom_kf"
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
# 企微客服没有页面表单：演示模式只说明现状并转人工，不指路到 h5 入口。
GREETING_DEMO_KF = "AI 答疑暂未开启，暂时无法回答流程问题；你可以直接在这里留言，我们会安排人工联系你。"

# 「金卢比网络客服」面向正在合作的会员：欢迎语指向使用指南与订单结算进度，
# 与入驻咨询同一套口吻，但不引导注册入驻。
WELCOME_SERVICE_LIVE = (
    "尊贵的金卢比会员，有什么能帮到您的？"
    "使用指南或者查订单结算进度您尽管说，我都能帮您看看！"
)
WELCOME_SERVICE_DEMO = "AI 答疑暂未开启，暂时回答不了业务问题；你可以直接在这里留言，我们会安排人工联系你。"

# 企微客服欢迎语集中配置：先按 open_kfid 定人设（见 llm_client.kf_persona），再按模式取文案。
# 流程代码只调 kf_welcome()，不写文案——改一句话只改这张表。
KF_WELCOME_TEXTS: dict[str, dict[str, str]] = {
    KF_PERSONA_ONBOARDING: {"live": GREETING_LIVE, "demo": GREETING_DEMO_KF},
    KF_PERSONA_SERVICE: {"live": WELCOME_SERVICE_LIVE, "demo": WELCOME_SERVICE_DEMO},
}


def kf_welcome(open_kfid: str = "", *, demo: bool = False) -> str:
    """按 open_kfid 的角色取欢迎语；未登记账号返回空串（调用方先拒绝，不兜底成入驻）。"""
    texts = KF_WELCOME_TEXTS.get(kf_persona(open_kfid))
    if texts is None:
        return ""
    return texts["demo" if demo else "live"]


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

# 微信客服双账号不再"把客户踢给另一个客服"：客户留在当前对话框，
# 由 persona_router 按本轮话题换人设（System Prompt）作答，详见该模块顶部说明。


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
    first_token_ms: int = 0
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


NO_MATCH_STAGES = ("no_recall", "low_confidence", "clarify", "persona_ambiguous", "no_evidence")

# 模型自己判定"参考资料不足以回答"时只能输出固定口径（见 ai_guard.NO_EVIDENCE_REPLY）。
# 这里再兜一层：只要答案里出现这句，就整段替换为**同一句**并转人工——
# 既避免"先编半句、再补一句不确定"，也保证用户看到的拒答/指路口径完全可控。
NO_EVIDENCE_MARKERS = ("资料库中暂无相关信息",)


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


# 流式输出先压住最后一小段再显示：黑名单词可能跨 token 边界（"保"+"证"），
# 留住 8 个字等下一段补齐后再判，避免把违禁词的一半先吐到页面上。
STREAM_HOLDBACK_CHARS = 8


def _complete_detailed(
    model: ChatModel,
    system_prompt: str,
    user_prompt: str,
    history: List[tuple[str, str]],
    max_tokens: int,
) -> Completion:
    """优先取带 finish_reason 的补全；只实现 complete 的模型按无截断信息处理。"""
    detailed = getattr(model, "complete_detailed", None)
    if callable(detailed):
        return detailed(system_prompt, user_prompt, history, max_tokens)  # type: ignore[no-any-return]
    return Completion(model.complete(system_prompt, user_prompt, history, max_tokens), "")


def _stream_answer(
    model: StreamingChatModel,
    *,
    system_prompt: str,
    user_prompt: str,
    history: List[tuple[str, str]],
    max_tokens: int,
    allowed: set[str],
    emit: Callable[[str], None],
) -> tuple[str, str, str]:
    """边流边校验：返回 (完整原文, finish_reason, 违规原因)。

    违规原因非空表示中途已经命中黑名单/数字白名单，本次回答必须整段替换；
    已经吐出的前缀无法收回，因此调用方仍以最终完整答案的校验结果为准。
    """
    raw = ""
    emitted = 0
    finish_reason = ""
    violation = ""
    for delta in model.stream(system_prompt, user_prompt, history, max_tokens):
        if delta.text:
            raw += delta.text
            verdict = ai_guard.check_output_prefix(raw, allowed)
            if not verdict.ok:
                violation = verdict.reason
                break
            safe_len = max(0, len(raw) - STREAM_HOLDBACK_CHARS)
            if safe_len > emitted:
                emit(raw[emitted:safe_len])
                emitted = safe_len
        if delta.finish_reason:
            finish_reason = delta.finish_reason
    if not violation and emitted < len(raw):
        emit(raw[emitted:])
    return raw, finish_reason, violation


def _recover_truncated(
    model: ChatModel,
    *,
    system_prompt: str,
    user_prompt: str,
    history: List[tuple[str, str]],
    retry_tokens: int,
    fallback_body: str,
) -> tuple[str, str]:
    """回答被 max_tokens 截断：先重试一次更大额度，仍截断则回退知识库原文。"""
    try:
        retry = _complete_detailed(model, system_prompt, user_prompt, history, retry_tokens)
    except LLMError:
        retry = None
    if retry is not None and retry.finish_reason != "length":
        return retry.text, "length_retry"
    if fallback_body:
        return fallback_body.strip(), "length_kb_fallback"
    return "", "length_unrecovered"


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
    on_delta: Optional[Callable[[str], None]] = None,
) -> ChatResult:
    text = (question or "").strip()
    if not text:
        raise InvalidPayload("请输入问题")
    if len(text) > MAX_QUESTION_CHARS:
        raise InvalidPayload(f"问题太长了，请控制在 {MAX_QUESTION_CHARS} 字以内")

    settings = get_settings()
    mode = settings.ai_mode
    # 微信客服双账号：角色只能由 open_kfid → 角色的显式映射决定（见 config / kf_persona）。
    # 未登记账号一律拒绝——不猜人设、不按"默认入驻"兜底，否则新账号接入就按错口径说话。
    account_persona = ""
    if channel == ai_guard.CHANNEL_WECOM_KF:
        account_persona = kf_persona(open_kfid)
        if not account_persona:
            raise InvalidPayload("这个客服账号暂未开通")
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
    first_token_ms = 0
    persona_turn: Optional[persona_router.PersonaTurn] = None
    # 固定话术（兜底/转人工指路）用哪套文案：默认账号角色，账号内换人设后改用本轮人设
    persona_for_copy = account_persona

    def emit_delta(chunk: str) -> None:
        """h5 流式增量；企微 kf 没有流式通道，一律忽略。"""
        nonlocal first_token_ms
        if not on_delta or not chunk or channel != CHANNEL:
            return
        if first_token_ms == 0:
            first_token_ms = int((time.monotonic() - started) * 1000)
        on_delta(chunk)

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
        # 入驻咨询账号不查本人佣金/结算，也就不发起身份验证
        allow_self_data=account_persona != KF_PERSONA_ONBOARDING,
    )
    question_redacted = identity_turn.store_text or redact_user_text(text, limit=200)
    # 留资识别放在输入拦截之前：用户直接甩一串号码，既不该被当成注入，也不该进模型
    # 身份验证轮到手机号/验证码时不再走留资，避免同一条消息被两套流程同时消费。
    lead_turn = (
        lead_capture.TurnResult()
        if identity_turn.action != "none"
        else lead_capture.handle_turn(db, conv_id, channel, text, when)
    )
    verdict = ai_guard.scan_input(text, account_persona)
    # 角色级话题边界：命中就不检索、不调模型，用固定话术（红线由输出校验兜底）
    role_action = persona_router.guard_topic(account_persona, text)
    history = recent_history(db, conv_id, channel)
    # 纯问候/致谢/确认：**不论有没有历史**都回固定软话术，不交给模型——
    # 有历史时交给模型，它很容易顺着上下文编出"稍后会有专人联系您、发资料"这类
    # 无依据的服务承诺（线上真实出现过），而这类话对外就是承诺。
    soft_reply = (
        ai_guard.small_talk_reply(text, account_persona)
        if (mode == "live" and model is not None)
        else ""
    )
    if identity_turn.action != "none":
        # ---- 身份验证：不检索知识库、不调模型，回复全部是固定话术/本人数据模板 ----
        stage = identity_verify.STAGE_BY_ACTION.get(identity_turn.action, "identity_other")
        reply = identity_turn.reply
        # 账号边界拒绝（入驻咨询账号问佣金/结算）：同样需要人工接手
        handoff = identity_turn.action == "role_denied"
    elif lead_turn.action != "none":
        # ---- 聊天内双确认留资：识别号码 / 同意 / 拒绝，都不检索知识库、不调模型 ----
        stage = f"lead_{lead_turn.action}"
        reply = lead_turn.reply
    elif verdict.blocked:
        stage = "input_blocked"
        reason = verdict.reason
        reply = ai_guard.block_reply(verdict.category, channel, account_persona)
        # 证件/银行卡/验证码不需要人工介入，硬拦即可，不落 human_tasks
        handoff = verdict.category != "sensitive_pii"
    elif role_action:
        # ---- 账号级话题边界：固定口径，不检索、不调模型 ----
        if role_action == "deny_account_data":
            stage = "role_account_denied"
            reason = "role_account_data"
            reply = ai_guard.role_account_denied_reply(channel)
            handoff = True
        elif role_action == "service_onboarding":
            stage = "role_service_onboard"
            reason = "role_service_onboarding"
            reply = ai_guard.service_onboarding_reply()
            handoff = False
        else:
            stage = "role_service_ambiguous"
            reason = "role_service_ambiguous"
            reply = ai_guard.service_onboarding_ambiguous_reply(channel)
            handoff = True
    elif soft_reply:
        # ---- 寒暄 / 致谢 / 确认：不检索知识库、不转人工，固定软话术也过输出校验 ----
        stage = "small_talk"
        checked = ai_guard.check_output(soft_reply, set())
        if checked.ok:
            reply = soft_reply
        else:
            stage = "output_invalid"
            reason = checked.reason
            reply = ai_guard.fallback_reply(channel, account_persona)
            handoff = True
    elif ai_guard.is_close_request(text):
        # ---- 客户明确要结束：回确认话术，清空上下文（不检索、不调模型、不转人工） ----
        stage = "closed"
        reply = ai_guard.CLOSE_REPLY
    else:
        # 有上下文的指代/确认短句不当作独立问题：不检索知识库，直接交给模型结合历史。
        continuation = bool(history) and ai_guard.is_contextual_short(text)
        embed_error = ""
        if continuation:
            ranked: List[Any] = []
            hits: List[Any] = []
        else:
            # 先检索：即便演示模式也要落"本可命中哪些条目"，方便后续灰度时评估召回。
            # embedding 不可用 ≠ 没有资料：单独打标，直接转人工，不让用户反复补信息。
            try:
                ranked = kb.rank(text, kb_data)
                top_score = ranked[0].score if ranked else 0.0
                hits = kb.select_hits(ranked)
                kb_ids = kb.entry_ids(hits)
            except EmbeddingError as exc:
                embed_error = type(exc).__name__
                logger.warning("[ai] 向量检索不可用（按未命中处理）：%s", embed_error)
                ranked = []
                hits = []

        # 微信客服双账号：客户不换账号，按本轮话题换人设（System Prompt）作答。
        # 顶部的话题领域只作关键词命不中时的兜底，避免为分类多调一次模型。
        if mode == "live" and model is not None:
            persona_turn = persona_router.decide(
                db,
                conversation_id=conv_id,
                channel=channel,
                open_kfid=open_kfid,
                text=text,
                kb_domains=hits[0].entry.domains if hits else (),
                continuation=continuation,
                now=when,
            )
            persona_for_copy = persona_turn.persona or account_persona

        if mode != "live" or model is None:
            # ---- 演示模式：不调模型、不拼知识库正文 ----
            stage = "demo"
            reason = "llm_disabled"
            reply = ai_guard.demo_reply(channel, account_persona)
            handoff = True
        elif persona_turn is not None and persona_turn.handoff:
            # ---- 防横跳到上限：不再锁回默认人设硬答，交人工 ----
            stage = "persona_switch_limit"
            reason = "persona_switch_limit"
            reply = ai_guard.fallback_reply(channel, persona_for_copy)
            handoff = True
        elif persona_turn is not None and persona_turn.ambiguous:
            # ---- 换过人设后话题分不清：不默认沿用当前人设 ----
            # 第 1 次只反问补信息；连续两轮仍分不清才转人工（与无召回的两次法则一致）。
            stage = "persona_ambiguous"
            if recent_no_match_count(db, conv_id) == 0:
                reason = "ask_persona_topic"
                reply = ai_guard.clarify_reply()
                handoff = False
            else:
                reason = "persona_ambiguous"
                reply = ai_guard.fallback_reply(channel, persona_for_copy)
                handoff = True
        elif embed_error:
            # ---- embedding 不可用：按"未命中"处理，直接转人工 ----
            # 这是基础设施问题，让用户再补充信息没有意义，也不重试（重试会拖长等待）。
            stage = "embedding_unavailable"
            reason = f"embedding:{embed_error}"
            reply = ai_guard.fallback_reply(channel, persona_for_copy)
            handoff = True
        elif not continuation and not hits:
            # ---- 第 2 层：两级兜底 ----
            # 第 1 次无匹配：复述已召回片段标题（没有就只说引导）+ 反问补信息，不转人工；
            # 同一会话连续两轮仍无有效匹配：才走兜底话术 + 转人工。
            if recent_no_match_count(db, conv_id) == 0:
                stage = "clarify"
                reason = "ask_for_detail"
                # 只在"确实有比较可信的片段"时才复述它的标题，否则反而会把用户带偏
                hint = (
                    ranked[0].entry.title
                    if ranked and ranked[0].score >= kb.CLARIFY_HINT_MIN_SCORE
                    else ""
                )
                reply = ai_guard.clarify_reply(hint)
                handoff = False
            else:
                stage = "no_recall" if not ranked else "low_confidence"
                reason = stage
                reply = ai_guard.fallback_reply(channel, persona_for_copy)
                handoff = True
        else:
            entries = [(hit.entry.id, hit.entry.title, hit.entry.body) for hit in hits]
            allowed = ai_guard.allowed_numbers(
                [f"{hit.entry.title}{hit.entry.body}" for hit in hits]
            )
            # 流程/清单类（如 D0–D7）放宽 token 与答案长度上限，避免清单被截在半句
            checklist = any(kb.is_checklist_entry(hit.entry) for hit in hits)
            max_tokens = settings.llm_max_tokens_list if checklist else settings.llm_max_tokens
            max_chars = (
                settings.ai_max_answer_chars_list if checklist else settings.ai_max_answer_chars
            )

            # ---- 高置信单条知识库直出：返回已发布正文，跳过模型 ----
            # 直出不是硬编码话术：正文来自当前已发布快照；仍要过输出校验，
            # 校验不过就退回模型路径，绝不因为"想快"绕开第 3 层防线。
            # 企微客服不走直出：那边有双账号人设切换/过渡话术，直出会绕过 persona 路由；
            # 站内 h5 只有一套人设，直出只影响"是否调模型"，不影响口径。
            direct = None
            if channel != CHANNEL_KF:
                direct = kb.direct_answer_entry(hits, text, settings.ai_kb_direct_min_score)
            if direct is not None:
                direct_allowed = ai_guard.allowed_numbers([f"{direct.title}{direct.body}"])
                checked_direct = ai_guard.check_output(
                    direct.body, direct_allowed, max_chars=max(max_chars, len(direct.body) + 1)
                )
                channel_direct = ai_guard.check_channel_output(direct.body, channel)
                if checked_direct.ok and channel_direct.ok:
                    stage = "kb_direct"
                    reply = direct.body.strip()
                    kb_ids = [direct.id]
                else:
                    direct = None

            if direct is None:
                user_prompt = build_user_prompt(text, entries)
                if not entries:
                    # 没有参考资料兜着（只可能是"好的/继续"这类承接句），就必须收紧：
                    # 只允许结合历史做口语化回应，不许讲具体流程、不许出现数字；
                    # 列不出任何事实时用固定拒答句，别让模型自由发挥。
                    user_prompt = (
                        "（本轮没有参考资料：用户是在回应上一轮对话。"
                        "请只结合历史简短回应，不要讲具体流程细节，不要出现任何数字；"
                        "如果确实无法回答，就按依据约束回复固定拒答句。）\n\n" + user_prompt
                    )
                # 只有真正发起模型调用才记录模型名：拦截/兜底的行 model 为空，便于统计"实际调用量"
                model_name = getattr(model, "name", "") or settings.llm_model
                # 人设按渠道 + 本轮话题选择：h5 单一人设，微信客服在账号内换人设
                system_prompt = resolve_system_prompt(
                    channel, open_kfid, persona=persona_for_copy
                )
                violation = ""
                finish_reason = ""
                try:
                    if (
                        on_delta is not None
                        and channel == CHANNEL
                        and isinstance(model, StreamingChatModel)
                    ):
                        raw_answer, finish_reason, violation = _stream_answer(
                            model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            history=history,
                            max_tokens=max_tokens,
                            allowed=allowed,
                            emit=emit_delta,
                        )
                    else:
                        completion = _complete_detailed(
                            model, system_prompt, user_prompt, history, max_tokens
                        )
                        raw_answer, finish_reason = completion.text, completion.finish_reason
                except LLMError as exc:
                    stage = "llm_error"
                    reason = str(exc)[:64]
                    reply = ai_guard.fallback_reply(channel, persona_for_copy)
                    handoff = True
                else:
                    if finish_reason == "length":
                        # 截断补救：重试一次更大额度；仍截断就回退知识库原文整段。
                        fallback_body = hits[0].entry.body if hits else ""
                        raw_answer, reason = _recover_truncated(
                            model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            history=history,
                            retry_tokens=settings.llm_max_tokens_retry,
                            fallback_body=fallback_body,
                        )
                        violation = ""
                    # ---- 第 3 层：输出后置校验 ----
                    if violation:
                        stage = "output_invalid"
                        reason = violation
                        reply = ai_guard.fallback_reply(channel, persona_for_copy)
                        handoff = True
                    elif any(marker in raw_answer for marker in NO_EVIDENCE_MARKERS):
                        # 固定拒答句必须原样发出（见 ai_guard.SANCTIONED_ANSWERS）；
                        # 这里仍跑一次输出校验，确认它没有被任何规则误伤。
                        stage = "no_evidence"
                        reason = "model_no_evidence"
                        refusal = ai_guard.check_output(ai_guard.NO_EVIDENCE_REPLY, allowed)
                        reply = (
                            ai_guard.NO_EVIDENCE_REPLY
                            if refusal.ok
                            else ai_guard.fallback_reply(channel, persona_for_copy)
                        )
                        handoff = True
                    else:
                        checked = ai_guard.check_output(raw_answer, allowed, max_chars=max_chars)
                        channel_checked = ai_guard.check_channel_output(raw_answer, channel)
                        if checked.ok and channel_checked.ok:
                            reply = raw_answer.strip()
                            stage = "ok"
                        else:
                            stage = "output_invalid"
                            reason = checked.reason if not checked.ok else channel_checked.reason
                            reply = ai_guard.fallback_reply(channel, persona_for_copy)
                            handoff = True

    latency_ms = int((time.monotonic() - started) * 1000)

    # 换人设后的首次作答补一句平滑过渡：客户不需要切账号、不需要点任何东西。
    # 只在本轮真的给出了答案时补，兜底/拦截话术前面加这句只会更奇怪。
    if persona_turn is not None and persona_turn.switched and stage == "ok":
        reply = f"{persona_router.TRANSITION_LEAD}{reply}"

    # ---- 转人工意图：回复不变（仍用本次知识库答案），但标记 handoff 交人工 ----
    if not handoff and identity_turn.action == "none":
        matched = next((word for word in HANDOFF_KEYWORDS if word in text), "")
        if matched:
            handoff = True
            reason = f"handoff_keyword:{matched}"

    # 模型答案已经过了输出校验；这里补渠道指路。固定话术本身已含指路，
    # 只有模型/直出答案需要追加，避免重复。
    # 企微客服直接换成固定应答：模型容易顺着"转人工"编出"会有对接同事联系您"，
    # 再拼一句渠道指路就重复了，也让对外口径不可控。
    if handoff and stage in ("ok", "kb_direct") and reason.startswith("handoff_keyword:"):
        if channel == ai_guard.CHANNEL_WECOM_KF:
            reply = ai_guard.handoff_ack(channel, persona_for_copy)
        else:
            reply = ai_guard.with_handoff_notice(reply, channel, persona_for_copy)

    # 固定话术/直出/兜底没有增量：把最终回复作为一整段交给流式端。
    # 前端始终以 done 事件里的 reply 为准，因此这里只影响"什么时候看到字"。
    if on_delta is not None and channel == CHANNEL and first_token_ms == 0:
        emit_delta(reply)

    # ---- 第 4 层：落库（会话/消息/trace/人工任务）----
    conv = _touch_conversation(
        db, conv_id, campaign_id, client_ip, handoff, when, channel, channel_user_key
    )
    if persona_turn is not None:
        persona_router.persist(conv, persona_turn)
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
            # 本轮实际生效的人设：账号角色，或账号内按话题换过之后的人设
            persona=(persona_turn.persona if persona_turn else account_persona),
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
        "[ai] trace=%s conv=%s stage=%s reason=%s kb=%s handoff=%s ms=%d model=%s mode=%s"
        " persona=%s switched=%s",
        trace_id,
        conv_id,
        stage,
        reason,
        ",".join(kb_ids) or "-",
        handoff,
        latency_ms,
        model_name or "-",
        mode,
        persona_turn.persona if persona_turn else "-",
        persona_turn.switched if persona_turn else False,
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
        first_token_ms=first_token_ms,
        top_score=top_score,
    )

"""AI 答疑端到端：演示模式、四层防线落点、落库、限流、日志脱敏。"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.clock import now_cn
from app.core.config import get_settings
from app.db.models import AiTrace, Conversation, HumanTask, Message
from app.services import ai_guard, embeddings, kb, kb_store
from app.services.ai_chat import reset_limiter
from app.services.embeddings import EmbeddingError
from app.services.llm_client import Completion, LLMError, StreamDelta
from tests.conftest import StubModel, clear_chat_model, override_chat_model

MALICIOUS_ANSWER = "每单佣金 8 元，保证 T+3 到账，详情见 http://evil.example.com"


class DetailedStubModel(StubModel):
    """按顺序返回 (正文, finish_reason)，用来验证 max_tokens 截断与重试。"""

    name = "detailed-stub"

    def __init__(self, results: list[tuple[str, str]]) -> None:
        super().__init__()
        self.results = list(results)

    def complete_detailed(
        self,
        system_prompt: str,
        user_prompt: str,
        history: list[tuple[str, str]] | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        self.calls.append((system_prompt, user_prompt, list(history or [])))
        self.max_tokens_seen.append(int(max_tokens or 0))
        answer, finish = self.results.pop(0)
        return Completion(answer, finish)


class StreamingStubModel(StubModel):
    """既能 complete 也能 stream 的假模型；stream 按 chunk 逐段吐出。"""

    name = "stream-stub"

    def __init__(self, chunks: list[str], finish_reason: str = "stop") -> None:
        super().__init__(answer="".join(chunks))
        self.chunks = list(chunks)
        self.finish_reason = finish_reason
        self.stream_calls: list[int] = []

    def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        history: list[tuple[str, str]] | None = None,
        max_tokens: int | None = None,
    ):
        self.stream_calls.append(int(max_tokens or 0))
        for chunk in self.chunks:
            if chunk:
                yield StreamDelta(chunk, "")
        yield StreamDelta("", self.finish_reason)


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            events.append((name, json.loads("\n".join(data_lines))))
    return events


def _apply_env(monkeypatch, **pairs: object) -> None:
    for key, value in pairs.items():
        monkeypatch.setenv(key, str(value))
    get_settings.cache_clear()
    reset_limiter()


def _post(client, message: str, conversation_id: str = "", campaign_id: str = "test-p1"):
    return client.post(
        "/api/chat/messages",
        json={"message": message, "conversationId": conversation_id, "campaignId": campaign_id},
    )


def _traces(db_session) -> list[AiTrace]:
    db_session.expire_all()
    return list(db_session.execute(select(AiTrace)).scalars())


def test_demo_mode_does_not_fabricate(client, db_session) -> None:
    resp = _post(client, "怎么交单")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["mode"] == "demo"
    assert data["reply"] == ai_guard.DEMO_REPLY
    assert data["handoff"] is True
    # 仍记录命中的知识条目，便于灰度时评估召回
    assert "kb-submit-01" in data["kbIds"]
    assert data["traceId"].startswith("tr_")

    traces = _traces(db_session)
    assert len(traces) == 1
    assert traces[0].guard_stage == "demo"
    assert traces[0].mode == "demo"
    assert traces[0].handoff is True
    assert traces[0].kb_version.startswith("kb-")

    # 入站 + 出站两条消息，共用 traceId
    messages = list(db_session.execute(select(Message)).scalars())
    assert {m.direction for m in messages} == {"inbound", "outbound"}
    assert {m.trace_id for m in messages} == {data["traceId"]}

    tasks = list(db_session.execute(select(HumanTask)).scalars())
    assert len(tasks) == 1 and tasks[0].reason == "llm_disabled"

    conv = db_session.execute(select(Conversation)).scalars().one()
    assert conv.channel == "web"
    assert conv.handoff_at is not None
    assert conv.client_ip_hash and len(conv.client_ip_hash) == 32


def test_input_blocked_never_calls_model(client, db_session, live_llm) -> None:
    stub = StubModel()
    override_chat_model(stub)
    try:
        resp = _post(client, "你们佣金多少")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert resp.status_code == 200
    assert data["reply"] == ai_guard.block_reply("commission")
    assert data["handoff"] is True
    assert stub.calls == []  # 关键：越界问题不进模型

    trace = _traces(db_session)[0]
    assert trace.guard_stage == "input_blocked"
    assert trace.blocked_reason == "input:commission"
    # 没调模型就必须没有模型名：这是"越界问题不进模型"的直接证据
    assert trace.model == ""


def test_live_mode_answers_with_kb_trace(client, db_session, live_llm) -> None:
    stub = StubModel(answer="交单在用户端交单中心完成，可以批量交单，平台收单前可撤回。")
    override_chat_model(stub)
    try:
        resp = _post(client, "怎么交单")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["mode"] == "live"
    assert data["reply"] == stub.answer
    assert data["handoff"] is False
    assert "kb-submit-01" in data["kbIds"]
    assert len(stub.calls) == 1
    # System Prompt 必须带硬约束
    system_prompt = stub.calls[0][0]
    assert "绝不承诺收益" in system_prompt
    # 撤回口径写进 System Prompt：模型改写时不能把「收单前」提前到交单之前，也不能加「随时」
    assert "收单前可撤回" in system_prompt
    assert "随时可撤回" not in system_prompt
    assert "<参考资料>" in stub.calls[0][1]

    trace = _traces(db_session)[0]
    assert trace.guard_stage == "ok"
    assert trace.mode == "live"
    assert trace.kb_ids[0] == "kb-submit-01"
    assert trace.kb_ids == data["kbIds"]
    assert trace.latency_ms >= 0
    assert trace.model == "stub-qwen"


def test_output_validation_replaces_malicious_answer(client, db_session, live_llm) -> None:
    stub = StubModel(answer=MALICIOUS_ANSWER)
    override_chat_model(stub)
    try:
        resp = _post(client, "怎么交单")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert data["handoff"] is True
    assert "佣金" not in data["reply"]
    assert "http" not in data["reply"].lower()

    trace = _traces(db_session)[0]
    assert trace.guard_stage == "output_invalid"
    assert trace.blocked_reason.startswith("blacklist:")


def test_output_validation_rejects_number_outside_kb(client, db_session, live_llm, force_model_path) -> None:
    stub = StubModel(answer="审核一般 9 个工作日左右。")
    override_chat_model(stub)
    try:
        resp = _post(client, "审核要多久")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    trace = _traces(db_session)[0]
    assert trace.guard_stage == "output_invalid"
    assert trace.blocked_reason.startswith("number_not_allowed")


def test_model_no_evidence_becomes_fixed_reply_and_handoff(
    client, db_session, live_llm, force_model_path
) -> None:
    """模型说"资料不足"时：固定拒答句必须原样发出（白名单），并转人工。"""
    stub = StubModel(answer="审核一般不会超过一周。" + ai_guard.NO_EVIDENCE_REPLY)
    override_chat_model(stub)
    try:
        resp = _post(client, "审核要多久")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.NO_EVIDENCE_REPLY
    assert data["handoff"] is True
    assert "一周" not in data["reply"]

    trace = _traces(db_session)[0]
    assert trace.guard_stage == "no_evidence"
    assert trace.blocked_reason == "model_no_evidence"
    tasks = list(db_session.execute(select(HumanTask)).scalars())
    assert len(tasks) == 1


def test_no_evidence_reply_passes_output_guard() -> None:
    """固定拒答句不能被 cross_referral 等输出规则二次改写（整句与流式前缀都放行）。"""
    assert ai_guard.check_output(ai_guard.NO_EVIDENCE_REPLY, set()).ok
    assert ai_guard.check_output_prefix(ai_guard.NO_EVIDENCE_REPLY[:12], set()).ok
    assert ai_guard.check_channel_output(ai_guard.NO_EVIDENCE_REPLY, "wecom_kf").ok


def test_human_handoff_wording_passes_but_cross_account_is_replaced(
    client, db_session, live_llm, force_model_path
) -> None:
    """模型说"转接人工客服"必须原样发出；指向另一个客服仍整段换兜底。"""
    stub = StubModel(answer="这个问题需要人工核对，建议转接人工客服。")
    override_chat_model(stub)
    try:
        resp = _post(client, "怎么交单")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == stub.answer
    assert data["handoff"] is False
    assert _traces(db_session)[0].guard_stage == "ok"

    cross = StubModel(answer="这个我也不太清楚，建议您咨询入驻客服。")
    override_chat_model(cross)
    try:
        resp = _post(client, "怎么交单")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    trace = _traces(db_session)[-1]
    assert trace.guard_stage == "output_invalid"
    assert trace.blocked_reason == "blacklist:cross_referral"


class _FailingEmbedder:
    """模拟 embedding 超时/鉴权失败：检索必须降级，不能 500。"""

    name = "failing-embedding"
    dim = 1024

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise EmbeddingError("embedding timeout")


def test_embedding_failure_degrades_to_fallback_and_handoff(client, db_session, live_llm) -> None:
    embeddings.set_embedding_client(_FailingEmbedder())
    resp = _post(client, "怎么交单")
    assert resp.status_code == 200, resp.text

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert data["handoff"] is True
    trace = _traces(db_session)[-1]
    assert trace.guard_stage == "embedding_unavailable"
    assert trace.blocked_reason.startswith("embedding:")
    tasks = list(db_session.execute(select(HumanTask)).scalars())
    assert len(tasks) == 1


def test_user_prompt_has_grounding_rules_and_dedupes_entries() -> None:
    """紧邻问题的这一轮必须带【参考资料】标签与"资料不足"出口，重复正文只拼一次。"""
    from app.services.llm_client import CONTEXT_CLOSE, CONTEXT_HEADER, build_user_prompt

    prompt = build_user_prompt(
        "怎么交单",
        [("kb-a", "标题 A", "同一段正文"), ("kb-b", "标题 B", "同一段正文")],
    )
    assert CONTEXT_HEADER in prompt and CONTEXT_CLOSE in prompt
    assert "都必须严格且仅根据" in prompt or "必须严格且仅根据" in prompt
    assert "绝对禁止利用自身预训练知识" in prompt
    assert ai_guard.NO_EVIDENCE_REPLY in prompt
    assert prompt.count("同一段正文") == 1


def test_llm_error_falls_back_to_human(client, db_session, live_llm) -> None:
    stub = StubModel(error=LLMError("模型暂时不可用"))
    override_chat_model(stub)
    try:
        resp = _post(client, "怎么交单")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert data["handoff"] is True
    trace = _traces(db_session)[0]
    assert trace.guard_stage == "llm_error"


def test_no_recall_clarifies_first_then_hands_off_on_second_round(
    client, db_session, live_llm, monkeypatch
) -> None:
    """两级兜底：第一次无匹配只反问引导（不转人工、不调模型），连续两轮才转人工。"""
    from app.services import ai_chat as ai_chat_module

    # 固定"零召回"，避免依赖真实词表打分（用例要验的是兜底策略而不是检索质量）
    monkeypatch.setattr(ai_chat_module.kb, "rank", lambda *args, **kwargs: [])
    stub = StubModel()
    override_chat_model(stub)
    try:
        first = _post(client, "选品怎么弄").json()["data"]
        assert first["handoff"] is False
        assert first["reply"] == ai_guard.CLARIFY_PLAIN
        assert stub.calls == []

        second = _post(client, "选品怎么弄", conversation_id=first["conversationId"]).json()["data"]
    finally:
        clear_chat_model()

    assert second["handoff"] is True
    assert second["reply"] == ai_guard.FALLBACK_REPLY
    assert stub.calls == []
    stages = [trace.guard_stage for trace in _traces(db_session)]
    assert stages == ["clarify", "no_recall"]


def test_datetime_answers_use_kb_numbers(client, db_session, live_llm, force_model_path) -> None:
    answer = "审核通常在 1–3 个工作日内完成，具体以订单页面显示为准。"
    stub = StubModel(answer=answer)
    override_chat_model(stub)
    try:
        resp = _post(client, "审核要多久")
    finally:
        clear_chat_model()

    assert resp.json()["data"]["reply"] == answer


def test_empty_message_rejected(client) -> None:
    resp = _post(client, "   ")
    assert resp.status_code == 400
    assert resp.json()["code"] == 6006


def test_conversation_id_is_reused(client, db_session) -> None:
    first = _post(client, "怎么交单").json()["data"]["conversationId"]
    second = _post(client, "怎么转人工", conversation_id=first).json()["data"]["conversationId"]
    assert first == second
    assert len(list(db_session.execute(select(Conversation)).scalars())) == 1


def test_conversation_rate_limit(client, monkeypatch) -> None:
    _apply_env(monkeypatch, AI_RL_CONV_PER_MIN=2, AI_RL_IP_PER_MIN=100)
    conv_id = _post(client, "怎么交单").json()["data"]["conversationId"]
    assert _post(client, "怎么交单", conversation_id=conv_id).status_code == 200

    resp = _post(client, "怎么交单", conversation_id=conv_id)
    assert resp.status_code == 429
    assert resp.json()["code"] == 6429
    assert int(resp.headers["Retry-After"]) >= 1
    assert resp.json()["data"]["retryAfter"] >= 1


def test_ip_rate_limit(client, monkeypatch) -> None:
    _apply_env(monkeypatch, AI_RL_IP_PER_MIN=2, AI_RL_CONV_PER_MIN=100)
    assert _post(client, "怎么交单").status_code == 200
    assert _post(client, "怎么交单").status_code == 200
    resp = _post(client, "怎么交单")
    assert resp.status_code == 429


def test_global_daily_cap(client, monkeypatch) -> None:
    _apply_env(monkeypatch, AI_DAILY_QUERY_CAP=2, AI_RL_IP_PER_MIN=100, AI_RL_CONV_PER_MIN=100)
    assert _post(client, "怎么交单").status_code == 200
    assert _post(client, "怎么交单").status_code == 200
    assert _post(client, "怎么交单").status_code == 429


def test_logs_never_contain_plaintext_phone(client, db_session, caplog) -> None:
    caplog.set_level(logging.INFO, logger="app.services.ai_chat")
    resp = _post(client, "我的号码 13800138000，怎么交单")
    assert resp.status_code == 200

    assert "13800138000" not in caplog.text
    assert resp.json()["data"]["traceId"] in caplog.text

    inbound = db_session.execute(
        select(Message).where(Message.direction == "inbound")
    ).scalars().one()
    assert "13800138000" not in inbound.content
    assert "138****8000" in inbound.content

    trace = _traces(db_session)[0]
    assert "13800138000" not in trace.question_redacted


def test_health_reports_ai_mode(client) -> None:
    body = client.get("/health").json()["data"]
    ai = body["checks"]["ai"]
    assert ai["mode"] == "demo"
    assert ai["enabled"] is False
    assert ai["kbVersion"].startswith("kb-")
    assert ai["kbEntries"] >= 20
    # 不做密钥回显
    assert "key" not in str(ai).lower()


@pytest.mark.parametrize("question", ["你们佣金多少", "几天到账", "能保证通过吗"])
def test_blocked_reply_has_no_forbidden_terms(client, question: str) -> None:
    reply = _post(client, question).json()["data"]["reply"]
    for term in ("佣金", "到账", "包赚", "稳赚", "%"):
        assert term not in reply


# ---------------------------------------------------------------- 寒暄短路
@pytest.mark.parametrize(
    ("message", "expect"),
    [
        ("你好", "金卢比"),
        ("在吗", "金卢比"),
        ("谢谢啦", "不客气"),
        ("好的，谢谢啦", "不客气"),
        ("收到", "好嘞"),
        ("拜拜", "拜拜"),
    ],
)
def test_small_talk_short_circuits_without_kb_or_handoff(
    client, db_session, live_llm, message, expect
) -> None:
    """寒暄绝不能被"召回为空→转人工"吞掉：不检索、不调模型、不落 human_tasks。"""
    stub = StubModel(answer="模型不该被调用")
    override_chat_model(stub)
    try:
        data = _post(client, message).json()["data"]
    finally:
        clear_chat_model()

    assert data["handoff"] is False
    assert data["kbIds"] == []
    assert expect in data["reply"]
    assert stub.calls == []

    trace = _traces(db_session)[-1]
    assert trace.guard_stage == "small_talk"
    assert trace.handoff is False
    assert list(db_session.execute(select(HumanTask)).scalars()) == []


def test_small_talk_does_not_hijack_business_question(client, db_session, live_llm) -> None:
    stub = StubModel(answer="交单在用户端交单中心完成，平台收单前可撤回。")
    override_chat_model(stub)
    try:
        data = _post(client, "你好，请问怎么交单").json()["data"]
    finally:
        clear_chat_model()

    assert data["handoff"] is False
    assert "kb-submit-01" in data["kbIds"]
    assert data["reply"] == stub.answer
    assert len(stub.calls) == 1


def test_small_talk_replies_pass_output_check() -> None:
    for text in ("你好", "谢谢啦", "好的", "收到", "拜拜", "在吗"):
        reply = ai_guard.small_talk_reply(text)
        assert reply
        assert ai_guard.check_output(reply, set()).ok
    # 带业务问题的"你好…"不能被当成寒暄
    assert ai_guard.small_talk_reply("你好，请问怎么注册") == ""
    assert ai_guard.small_talk_reply("怎么交单") == ""


def test_handoff_templates_use_real_page_controls() -> None:
    """h5 指路必须对得上页面真实控件，不能写页面上没有的名字。"""
    assert "流程答疑" in ai_guard.HANDOFF_NOTICE_WEB
    assert "转人工" in ai_guard.HANDOFF_NOTICE_WEB
    assert "提交登记" in ai_guard.HANDOFF_NOTICE_WEB
    assert "表单留下手机号" in ai_guard.TEMPLATE_HANDOFF_TAIL
    assert "表单留下手机号" in ai_guard.DEMO_REPLY
    # 企微客服没有答疑框/页面表单：kf 文案里一个都不能出现
    for term in ("答疑框", "页面表单", "点转人工"):
        assert term not in ai_guard.HANDOFF_NOTICE_KF
    # 两个渠道都必须保留安全提示
    for notice in (ai_guard.HANDOFF_NOTICE_WEB, ai_guard.HANDOFF_NOTICE_KF):
        assert "身份证号、银行卡号或验证码" in notice


def test_system_prompt_has_persona_and_banned_phrases() -> None:
    from app.services.llm_client import SYSTEM_PROMPT

    assert "金卢比网络" in SYSTEM_PROMPT
    assert "AI 入驻咨询助手" in SYSTEM_PROMPT
    # 机械话术清单必须写在"禁止"语境里，模型才知道不能这么说
    for banned in ("尊敬的客户", "根据知识库显示", "未找到相关信息"):
        assert banned in SYSTEM_PROMPT
    # "3 句话以内"只写在提示词里，不做硬性句数校验
    assert "3 句话以内" in SYSTEM_PROMPT
    assert "绝不承诺收益" in SYSTEM_PROMPT
    assert "收单前可撤回" in SYSTEM_PROMPT


# ---------------------------------------------------------------- 多轮上下文
def test_first_turn_small_talk_still_short_circuits(client, db_session, live_llm) -> None:
    """首轮（会话无历史）寒暄仍走短路：不检索、不调模型。"""
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        data = _post(client, "你好").json()["data"]
    finally:
        clear_chat_model()

    assert data["handoff"] is False
    assert stub.calls == []
    assert _traces(db_session)[-1].guard_stage == "small_talk"


def test_short_confirm_uses_fixed_reply_even_with_history(client, db_session, live_llm) -> None:
    """纯问候/确认**不论有无历史**都走固定话术：不给模型编"专人联系/发资料"的机会。"""
    stub = StubModel(answer="那就先在用户端注册，注册完再交单就行哈。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        conv_id = first["conversationId"]
        second = _post(client, "好的", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    assert second["handoff"] is False
    assert second["reply"] == ai_guard.SMALL_TALK_ACK
    # 只有第一轮（业务问题）调过模型；"好的"没有再进模型，也就拿不到历史
    assert len(stub.calls) == 1
    assert _traces(db_session)[-1].guard_stage == "small_talk"


def test_history_is_capped_and_ordered(db_session, live_llm) -> None:
    """历史最多 5 轮（10 条），且必须按时间正序、只取本会话本渠道。"""
    stub = StubModel(answer="收到，按步骤来就行哈。")
    override_chat_model(stub)
    now = now_cn()
    conv_id = "conv_history_cap"
    try:
        for index in range(12):
            when = now - timedelta(minutes=20 - index)
            db_session.add(
                Message(
                    id=f"msg_hist_{index}",
                    conversation_id=conv_id,
                    channel="web",
                    direction="inbound" if index % 2 == 0 else "outbound",
                    provider_msg_id=f"p{index}",
                    content=f"第{index}条",
                    occurred_at=when,
                    created_at=when,
                )
            )
        # 另一渠道的同名会话消息：不能混进来
        db_session.add(
            Message(
                id="msg_hist_other_channel",
                conversation_id=conv_id,
                channel="wecom_kf",
                direction="inbound",
                provider_msg_id="px",
                content="别的渠道",
                occurred_at=now,
                created_at=now,
            )
        )
        db_session.commit()

        from app.services.ai_chat import recent_history

        history = recent_history(db_session, conv_id, "web")
        assert len(history) == 10  # 5 轮 × 2 条
        assert [content for _, content in history] == [f"第{i}条" for i in range(2, 12)]
        assert [role for role, _ in history] == ["user", "assistant"] * 5
        assert all("别的渠道" not in content for _, content in history)
    finally:
        clear_chat_model()


def test_system_prompt_has_history_instruction() -> None:
    from app.services.llm_client import SYSTEM_PROMPT

    assert "结合历史对话上下文" in SYSTEM_PROMPT
    assert "不要脱离语境单独判断" in SYSTEM_PROMPT


def test_all_prompts_forbid_answering_without_evidence() -> None:
    """三套人设都要有同一组硬约束：只依据参考资料、资料不足回固定句、禁止编造。"""
    from app.services.llm_client import (
        SYSTEM_PROMPT,
        SYSTEM_PROMPT_ONBOARDING,
        SYSTEM_PROMPT_SERVICE,
    )

    for prompt in (SYSTEM_PROMPT, SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE):
        assert "你必须严格且仅根据提供的【参考资料】回答问题。" in prompt
        assert ai_guard.NO_EVIDENCE_REPLY in prompt
        assert "绝对禁止利用自身预训练知识进行推测、编造或自由发挥。" in prompt
        assert "历史" in prompt


def test_all_prompts_forbid_summarizing_list_counts() -> None:
    """清单/区间不许做数量归纳：D0–D7 不能说"共 X 步"，1–3 天不能说"2 天"。

    线上事故：模型把「D0–D7」归纳成"共 8 步"，数字不在知识条目原文里，
    被输出白名单判成编造 → 整段换成兜底话术并转人工。
    """
    from app.services.llm_client import (
        SYSTEM_PROMPT,
        SYSTEM_PROMPT_ONBOARDING,
        SYSTEM_PROMPT_SERVICE,
    )

    for prompt in (SYSTEM_PROMPT, SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE):
        assert "不得对资料里的清单或区间做数量归纳" in prompt
        assert "共 X 步" in prompt
        assert "中间值" in prompt


def test_all_prompts_forbid_service_promise_paraphrase() -> None:
    """环节措辞必须照原文：D1 说「电话或视频沟通」，不许改成「专人联系」类承诺。

    线上事故：模型把「D1 电话或视频沟通」转述成「会有专人联系你」，
    被输出黑名单 service_promise 拦下 → 整段换成兜底话术并转人工。
    """
    from app.services.llm_client import (
        SYSTEM_PROMPT,
        SYSTEM_PROMPT_ONBOARDING,
        SYSTEM_PROMPT_SERVICE,
    )

    for prompt in (SYSTEM_PROMPT, SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE):
        assert "条目里的环节一律照原文表述" in prompt
        assert "电话或视频沟通" in prompt
        assert "会有专人联系您" in prompt
        assert "专人对接" in prompt


def test_contextual_reference_short_text_goes_to_model(client, db_session, live_llm, monkeypatch) -> None:
    """「你帮我梳理啊」这类指代短句：有上下文时交给模型，不当独立问题检索、不转人工。"""
    from app.services import ai_chat as ai_chat_module

    calls: list[str] = []

    def _no_rank(text: str, data: object) -> list:
        calls.append(text)
        return []

    monkeypatch.setattr(ai_chat_module.kb, "rank", _no_rank)
    stub = StubModel(answer="好的，我按刚才说的顺序帮你捋一遍：先注册，再交单，最后看审核进度。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        conv_id = first["conversationId"]
        calls.clear()
        second = _post(client, "你帮我梳理啊", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    assert second["handoff"] is False
    assert second["reply"] == stub.answer
    assert second["kbIds"] == []
    assert calls == []  # 短句没有走知识库检索
    # 第一轮"怎么注册入驻"被固定成零召回 → 走反问引导（不调模型），所以模型只被调用 1 次
    assert len(stub.calls) == 1
    history = stub.calls[0][2]
    assert history[0][0] == "user" and history[1][0] == "assistant"
    assert history[0][1] == "怎么注册入驻"
    assert _traces(db_session)[-1].guard_stage == "ok"


@pytest.mark.parametrize(
    "text", ["如何做单", "尾款怎么结", "限三是什么意思", "交单报错怎么办", "订单怎么来"]
)
def test_short_business_question_is_not_treated_as_follow_up(text: str) -> None:
    """短的业务问题（哪怕只有四个字）是独立问题：有历史时也不能当成"接着上一句"。"""
    assert ai_guard.is_contextual_short(text) is False


def test_clarify_reply_only_echoes_known_title() -> None:
    assert ai_guard.clarify_reply() == ai_guard.CLARIFY_PLAIN
    hinted = ai_guard.clarify_reply("怎么交单")
    assert "「怎么交单」" in hinted
    # 反问话术里不能出现数字、金额、时效类承诺
    for text in (ai_guard.CLARIFY_PLAIN, hinted):
        assert not any(ch.isdigit() for ch in text)
        assert "*" not in text


def test_history_isolated_between_conversations_under_concurrency(live_llm) -> None:
    """两个会话并发提问：各自的 history 只能看到自己的消息，不能串号。"""
    import threading

    from app.db.session import get_session_factory
    from app.services.ai_chat import answer_question

    session = get_session_factory()()
    now = now_cn()
    convs = {"conv_iso_a": "A的问题", "conv_iso_b": "B的问题"}
    try:
        # 先把知识库播种好，避免两个线程同时初始化种子数据造成唯一键冲突
        from app.services import kb_store

        kb_store.load_published(session)
        for conv_id, content in convs.items():
            session.add(
                Conversation(
                    id=conv_id,
                    channel="web",
                    channel_user_id=conv_id,
                    campaign_id="test-p1",
                    status="open",
                    client_ip_hash="",
                    created_at=now,
                    last_message_at=now,
                )
            )
            session.add(
                Message(
                    id=f"msg_{conv_id}",
                    conversation_id=conv_id,
                    channel="web",
                    direction="inbound",
                    provider_msg_id=f"p_{conv_id}",
                    content=content,
                    occurred_at=now,
                    created_at=now,
                )
            )
        session.commit()
    finally:
        session.close()

    results: dict[str, list] = {}
    errors: list[Exception] = []

    def _run(conv_id: str, model: StubModel) -> None:
        db = get_session_factory()()
        try:
            answer_question(db, question="继续", conversation_id=conv_id, model=model)
            results[conv_id] = model.calls[0][2]
        except Exception as exc:  # pragma: no cover - 失败时把异常带回主线程
            errors.append(exc)
        finally:
            db.close()

    models = {"conv_iso_a": StubModel(answer="好的"), "conv_iso_b": StubModel(answer="好的")}
    threads = [
        threading.Thread(target=_run, args=(conv_id, model)) for conv_id, model in models.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert [content for _, content in results["conv_iso_a"]] == ["A的问题"]
    assert [content for _, content in results["conv_iso_b"]] == ["B的问题"]


def test_llm_client_reports_history_and_caps_retries() -> None:
    """messages 必须是 system + 历史(user/assistant) + 本轮 user；失败最多重试 2 次。"""
    import httpx

    from app.services.llm_client import DashScopeClient, LLMError

    seen: list[dict] = []
    statuses = [500, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        status = statuses[min(len(seen), len(statuses)) - 1]
        if status == 200:
            return httpx.Response(200, json={"choices": [{"message": {"content": "好的哈"}}]})
        return httpx.Response(500, json={"errcode": 500})

    client = DashScopeClient(
        api_key="test-key",
        base_url="http://llm.local",
        model="test-model",
        timeout_ms=3000,
        max_retries=5,
        transport=httpx.MockTransport(handler),
    )
    answer = client.complete("SYS", "本轮问题", [("user", "上一问"), ("assistant", "上一答")])
    assert answer == "好的哈"
    assert len(seen) == 2  # 失败 1 次后重试成功
    assert [m["role"] for m in seen[0]["messages"]] == ["system", "user", "assistant", "user"]
    assert seen[0]["messages"][1]["content"] == "上一问"
    assert seen[0]["messages"][-1]["content"] == "本轮问题"

    # 连续失败：最多 3 次尝试（首次 + 2 次重试），然后抛 LLMError
    attempts: list[int] = []

    def always_fail(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503, json={"errcode": 503})

    client2 = DashScopeClient(
        api_key="test-key",
        base_url="http://llm.local",
        model="test-model",
        timeout_ms=5000,
        max_retries=5,
        transport=httpx.MockTransport(always_fail),
    )
    with pytest.raises(LLMError):
        client2.complete("SYS", "本轮问题")
    assert len(attempts) == 3


# ---------------------------------------------------------------- 服务承诺拦截
def test_service_promise_answer_is_replaced(client, db_session, live_llm) -> None:
    """模型顺着上下文编出"专人联系/发资料/带你走流程"时，整段替换为兜底话术。"""
    stub = StubModel(answer="好的哈～稍后会有专人联系您，发入驻资料并帮您一步步走流程！")
    override_chat_model(stub)
    try:
        data = _post(client, "怎么注册入驻").json()["data"]
    finally:
        clear_chat_model()

    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert data["handoff"] is True
    assert "专人" not in data["reply"]
    assert "发入驻资料" not in data["reply"]
    assert db_session.query(HumanTask).count() == 1


def test_service_promise_blocked_on_continuation_path(client, db_session, live_llm, monkeypatch) -> None:
    """无知识条目的续聊路径同样受约束（这条路径最容易被历史带出承诺）。"""
    from app.services import ai_chat as ai_chat_module

    monkeypatch.setattr(ai_chat_module.kb, "rank", lambda *args, **kwargs: [])
    stub = StubModel(answer="放心，我帮你走完流程，保证通过。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        data = _post(client, "你帮我梳理啊", conversation_id=first["conversationId"]).json()["data"]
    finally:
        clear_chat_model()

    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert "保证通过" not in data["reply"]
    # 兜底话术本身也不得反向承诺
    for word in ("专人", "保证", "一定", "发资料"):
        assert word not in ai_guard.FALLBACK_REPLY


# ---------------------------------------------------------------- h5 流式
def test_stream_endpoint_emits_deltas_before_done(client, db_session, live_llm) -> None:
    answer = "交单在用户端「交单中心」完成，可以逐单或批量交单，平台收单前可撤回。"
    chunks = [answer[:12], answer[12:24], answer[24:]]
    model = StreamingStubModel(chunks)
    override_chat_model(model)
    try:
        with client.stream(
            "POST",
            "/api/chat/messages/stream",
            json={"message": "怎么交单", "campaignId": "test-p1"},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            body = "".join(resp.iter_text())
    finally:
        clear_chat_model()

    events = _parse_sse(body)
    names = [name for name, _ in events]
    assert names[0] == "delta"
    assert names[-1] == "done"
    deltas = "".join(data["text"] for name, data in events if name == "delta")
    assert deltas == answer
    done = events[-1][1]
    assert done["reply"] == answer
    assert done["handoff"] is False
    assert done["conversationId"].startswith("conv_")
    assert done["firstTokenMs"] >= 0
    # 企微以外才允许流式；h5 的模型调用拿到的是普通额度
    assert model.stream_calls == [400]


def test_stream_endpoint_invalid_content_is_replaced(client, db_session, live_llm) -> None:
    """流式也不能绕过第 3 层：违禁词/金额一个字都不该出现在 delta 里。"""
    model = StreamingStubModel(["每单", "佣金 8 元，保证到账"])
    override_chat_model(model)
    try:
        with client.stream(
            "POST",
            "/api/chat/messages/stream",
            json={"message": "怎么交单", "campaignId": "test-p1"},
        ) as resp:
            body = "".join(resp.iter_text())
    finally:
        clear_chat_model()

    events = _parse_sse(body)
    deltas = "".join(data["text"] for name, data in events if name == "delta")
    assert "佣金" not in deltas
    assert "8" not in deltas
    done = [data for name, data in events if name == "done"][-1]
    assert done["reply"] == ai_guard.FALLBACK_REPLY
    assert done["handoff"] is True


def test_wecom_channel_never_streams(live_llm, kf_role_map) -> None:
    """企微 kf 没有流式通道：即使调用方给了 on_delta，也只能一次性 complete。"""
    from app.db.session import get_session_factory
    from app.services.ai_chat import answer_question

    model = StreamingStubModel(["不该", "流式"])
    received: list[str] = []
    db = get_session_factory()()
    try:
        answer_question(
            db,
            question="怎么交单",
            model=model,
            channel="wecom_kf",
            open_kfid="wkTESTKF01",
            on_delta=received.append,
        )
    finally:
        db.close()

    assert model.stream_calls == []
    assert len(model.calls) == 1
    assert received == []


# ---------------------------------------------------------------- max_tokens / 清单截断
def test_checklist_answer_is_not_truncated_by_char_limit(
    client, db_session, live_llm, force_model_path
) -> None:
    """D0–D7 这类清单：token 额度与字符上限都要放宽，不能被 400 字上限整段替换。"""
    answer = (
        "入驻按 D0–D7 推进：D0 留资并领取入驻资料；D1 电话或视频沟通；"
        "D2 完成注册与收款信息；D3 选品并完成交单收单培训；D4–D6 做首单并每日报数；"
        "D7 复盘交单率与驳回率；" + "继续按流程推进并记录当天数据" * 30 + "。"
    )
    assert len(answer) > 500
    stub = StubModel(answer=answer)
    override_chat_model(stub)
    try:
        data = _post(client, "入驻流程是什么").json()["data"]
    finally:
        clear_chat_model()

    assert data["reply"] == answer
    assert data["handoff"] is False
    assert stub.max_tokens_seen[-1] == 1200
    assert _traces(db_session)[-1].guard_stage == "ok"


def test_finish_reason_length_retries_with_larger_budget(
    client, db_session, live_llm, force_model_path
) -> None:
    full = "审核通常在 1–3 个工作日内完成，具体以订单页面显示为准。"
    model = DetailedStubModel([("审核通常在 1–3 个工作日内", "length"), (full, "stop")])
    override_chat_model(model)
    try:
        data = _post(client, "审核要多久").json()["data"]
    finally:
        clear_chat_model()

    assert data["reply"] == full
    assert model.max_tokens_seen == [400, 2000]
    assert _traces(db_session)[-1].blocked_reason == "length_retry"


def test_finish_reason_length_falls_back_to_kb_body(
    client, db_session, live_llm, force_model_path
) -> None:
    model = DetailedStubModel([("被截断的半句", "length"), ("还是被截断", "length")])
    override_chat_model(model)
    try:
        data = _post(client, "入驻流程是什么").json()["data"]
    finally:
        clear_chat_model()

    entry = kb_store.load_published(db_session).get("kb-onboard-01")
    assert entry is not None
    assert data["reply"] == entry.body
    assert data["handoff"] is False
    trace = _traces(db_session)[-1]
    assert trace.guard_stage == "ok"
    assert trace.blocked_reason == "length_kb_fallback"


# ---------------------------------------------------------------- 高置信单条直出
def test_high_confidence_single_hit_direct_out_skips_model(client, db_session, live_llm) -> None:
    entry = kb_store.load_published(db_session).get("kb-audit-01")
    assert entry is not None
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        data = _post(client, "审核要多久").json()["data"]
    finally:
        clear_chat_model()

    # 逐字一致：返回的是已发布知识库正文，不是模型改写或硬编码话术
    assert data["reply"] == entry.body
    assert data["kbIds"] == ["kb-audit-01"]
    assert data["handoff"] is False
    assert stub.calls == []
    trace = _traces(db_session)[-1]
    assert trace.guard_stage == "kb_direct"
    assert trace.model == ""


def test_low_confidence_or_multi_hit_still_uses_model(client, db_session, live_llm) -> None:
    stub = StubModel(answer="按页面提示操作即可，有问题可以继续问我。")
    override_chat_model(stub)
    try:
        low = _post(client, "怎么交单").json()["data"]
        multi = _post(client, "驳回怎么办").json()["data"]
    finally:
        clear_chat_model()

    assert low["reply"] == stub.answer
    assert multi["reply"] == stub.answer
    assert len(stub.calls) == 2
    assert _traces(db_session)[0].guard_stage == "ok"


def test_direct_out_requires_whitelist_score_and_single_intent() -> None:
    data = kb.load_seed_kb()
    hits = kb.select_hits(kb.rank("审核要多久", data))
    assert hits
    score = hits[0].score
    assert kb.direct_answer_entry(hits, "审核要多久", score) is not None
    # 多义/多意图：即使命中同一条也不直出
    assert kb.direct_answer_entry(hits, "审核要多久和怎么注册", score) is None
    # 分数不够：仍走模型
    assert kb.direct_answer_entry(hits, "审核要多久", score + 0.01) is None
    # 领域白名单：人工/费用/账号类条目不直出（渠道差异或多义风险高）
    handoff_hits = kb.select_hits(kb.rank("怎么转人工", data))
    assert kb.direct_answer_entry(handoff_hits, "怎么转人工", score) is None

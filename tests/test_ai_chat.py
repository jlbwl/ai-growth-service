"""AI 答疑端到端：演示模式、四层防线落点、落库、限流、日志脱敏。"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import AiTrace, Conversation, HumanTask, Message
from app.services import ai_guard
from app.services.ai_chat import reset_limiter
from app.services.llm_client import LLMError
from tests.conftest import StubModel, clear_chat_model, override_chat_model

MALICIOUS_ANSWER = "每单佣金 8 元，保证 T+3 到账，详情见 http://evil.example.com"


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
    assert "随时" not in system_prompt
    assert "知识条目" in stub.calls[0][1]

    trace = _traces(db_session)[0]
    assert trace.guard_stage == "ok"
    assert trace.mode == "live"
    assert trace.kb_ids == ["kb-submit-01"]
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


def test_output_validation_rejects_number_outside_kb(client, db_session, live_llm) -> None:
    stub = StubModel(answer="审核一般 7 个工作日左右。")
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


def test_no_recall_hands_off_without_calling_model(client, db_session, live_llm) -> None:
    stub = StubModel()
    override_chat_model(stub)
    try:
        resp = _post(client, "今天天气怎么样")
    finally:
        clear_chat_model()

    data = resp.json()["data"]
    assert data["reply"] == ai_guard.FALLBACK_REPLY
    assert data["handoff"] is True
    assert stub.calls == []
    assert _traces(db_session)[0].guard_stage in ("no_recall", "low_confidence")


def test_datetime_answers_use_kb_numbers(client, db_session, live_llm) -> None:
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

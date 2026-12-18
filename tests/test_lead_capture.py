"""聊天内双确认留资：识别号码 → 征询同意 → 同意建线索 / 拒绝不建 / 过期不用。"""

from __future__ import annotations

import logging
from datetime import timedelta

from app.core.clock import now_cn
from app.db.models import Lead, Message
from tests.conftest import StubModel, clear_chat_model, override_chat_model

PHONE = "13800004400"
TAIL = "4400"


def _use_fake_promo(monkeypatch, fake_promo):
    from app.services import lead_capture

    monkeypatch.setattr(lead_capture, "_promo_factory", lambda: fake_promo)


def _post(client, message: str, conversation_id: str = ""):
    return client.post(
        "/api/chat/messages",
        json={"message": message, "conversationId": conversation_id, "campaignId": "test-p1"},
    )


def test_phone_prompt_does_not_create_lead(client, db_session, live_llm, fake_promo, monkeypatch):
    from app.services import lead_capture

    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        data = _post(client, PHONE).json()["data"]
    finally:
        clear_chat_model()

    assert data["handoff"] is False
    assert data["kbIds"] == []
    assert stub.calls == []  # 不进模型
    assert f"尾号 {TAIL}" in data["reply"]
    assert "回复「同意」即表示你同意《个人信息处理规则》" in data["reply"]
    assert db_session.query(Lead).count() == 0  # 只征询，不建线索
    assert fake_promo.calls == []

    # 正文按掩码落库；原值只挂在这一条消息的 phone_e164 上
    msg = (
        db_session.query(Message)
        .filter(Message.conversation_id == data["conversationId"], Message.direction == "inbound")
        .first()
    )
    assert PHONE not in msg.content
    assert "138****4400" in msg.content
    assert msg.phone_e164 == PHONE
    assert lead_capture.CONSENT_VERSION


def test_agree_creates_lead_with_consent_evidence(
    client, db_session, live_llm, fake_promo, monkeypatch
):
    from app.services import lead_capture

    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        first = _post(client, PHONE).json()["data"]
        conv_id = first["conversationId"]
        agreed = _post(client, "同意", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    assert agreed["reply"] == lead_capture.REGISTERED_REPLY
    assert agreed["handoff"] is False

    lead = db_session.query(Lead).one()
    assert lead.channel == "web"
    assert lead.phone_tail == TAIL
    assert lead.consent_version == lead_capture.CONSENT_VERSION
    assert lead.consent_text_hash == lead_capture.CONSENT_TEXT_HASH
    assert lead.consent_source == "h5_form"
    assert fake_promo.calls and fake_promo.calls[0]["phone"] == PHONE

    # 同意后清空原值，避免被反复消费
    pending = (
        db_session.query(Message)
        .filter(Message.conversation_id == conv_id, Message.phone_e164.isnot(None))
        .all()
    )
    assert pending == []


def test_decline_does_not_create_lead(client, db_session, live_llm, fake_promo, monkeypatch):
    from app.services import lead_capture

    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        first = _post(client, PHONE).json()["data"]
        declined = _post(client, "不同意", conversation_id=first["conversationId"]).json()["data"]
    finally:
        clear_chat_model()

    assert declined["reply"] == lead_capture.DECLINED_REPLY
    assert db_session.query(Lead).count() == 0
    assert fake_promo.calls == []


def test_expired_pending_phone_is_not_used(client, db_session, live_llm, fake_promo, monkeypatch):
    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="这也是一个有知识库依据的回答。")
    override_chat_model(stub)
    try:
        first = _post(client, PHONE).json()["data"]
        conv_id = first["conversationId"]
        # 把那条带号码的消息推到 TTL（1800s）之外
        db_session.query(Message).filter(Message.conversation_id == conv_id).update(
            {Message.occurred_at: now_cn() - timedelta(seconds=1801)}
        )
        db_session.commit()

        agreed = _post(client, "同意", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    # 过期后不再自动使用该号码：这句"同意"回到正常答疑流程
    assert agreed["reply"] != "已登记啦，稍后会有同事联系你哈。"
    assert db_session.query(Lead).count() == 0
    assert fake_promo.calls == []


def test_same_phone_within_24h_is_duplicate(client, db_session, live_llm, fake_promo, monkeypatch):
    from app.services import lead_capture

    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        first = _post(client, PHONE).json()["data"]
        _post(client, "同意", conversation_id=first["conversationId"])
        second = _post(client, PHONE).json()["data"]
        again = _post(client, "我同意", conversation_id=second["conversationId"]).json()["data"]
    finally:
        clear_chat_model()

    assert again["reply"] == lead_capture.DUPLICATE_REPLY
    assert db_session.query(Lead).count() == 1
    assert len(fake_promo.calls) == 1


def test_phone_never_appears_in_logs(client, db_session, live_llm, fake_promo, monkeypatch, caplog):
    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    caplog.set_level(logging.INFO)
    try:
        data = _post(client, PHONE).json()["data"]
        _post(client, "同意", conversation_id=data["conversationId"])
    finally:
        clear_chat_model()

    assert PHONE not in caplog.text


def test_kf_channel_uses_wecom_consent_source(
    db_session, live_llm, fake_promo, monkeypatch, kf_role_map
):
    from app.services import lead_capture
    from app.services.ai_chat import answer_question

    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    conv_id = "conv_kf_lead_1"

    prompt = answer_question(
        db_session,
        question=PHONE,
        conversation_id=conv_id,
        campaign_id="kf:wkTESTKF01",
        model=stub,
        channel="wecom_kf",
        channel_user_id="wmExternalUser01",
        open_kfid="wkTESTKF01",
    )
    assert f"尾号 {TAIL}" in prompt.reply

    agreed = answer_question(
        db_session,
        question="同意并继续",
        conversation_id=conv_id,
        campaign_id="kf:wkTESTKF01",
        model=stub,
        channel="wecom_kf",
        channel_user_id="wmExternalUser01",
        open_kfid="wkTESTKF01",
    )
    assert agreed.reply == lead_capture.REGISTERED_REPLY
    lead = db_session.query(Lead).one()
    assert lead.channel == "wecom_kf"
    assert lead.consent_source == "wecom_session"


def test_id_card_still_blocked_even_with_lead_flow(client, db_session, live_llm, fake_promo, monkeypatch):
    _use_fake_promo(monkeypatch, fake_promo)
    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        data = _post(client, "我的身份证号是 110101199001011234").json()["data"]
    finally:
        clear_chat_model()

    # 证件/银行卡/验证码仍硬拦：不建线索、不进模型、不落人工任务
    assert stub.calls == []
    assert db_session.query(Lead).count() == 0
    assert "身份证" in data["reply"] and "不会记录" in data["reply"]
    assert data["handoff"] is False

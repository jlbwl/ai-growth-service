"""会话结束与上下文重置：关键词 / 落地页入口 / 内部接口 / 超时共用同一个 service。

为什么要把"共用"写成断言：这四条路径最容易漂移的就是"企微会话有没有真的结束"
和"本地上下文有没有清"——少做一步就会出现"本地以为结束了、企微还挂在人工"。
"""

from __future__ import annotations

from app.core.clock import now_cn
from app.db import wecom_models  # noqa: F401  确保建表时收录 kf 队列表
from app.db.models import Conversation, Message
from app.services import ai_guard
from tests.conftest import StubModel, clear_chat_model, override_chat_model, sign_internal


def _post(client, message: str, conversation_id: str = ""):
    return client.post(
        "/api/chat/messages",
        json={"message": message, "conversationId": conversation_id, "campaignId": "test-p1"},
    )


def test_close_keyword_resets_context_and_next_message_is_fresh(
    client, db_session, live_llm
) -> None:
    stub = StubModel(answer="那就先在用户端注册哈。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        conv_id = first["conversationId"]
        assert stub.calls and stub.calls[0][2] == []

        closed = _post(client, "结束咨询", conversation_id=conv_id).json()["data"]
        assert closed["reply"] == ai_guard.CLOSE_REPLY
        assert closed["handoff"] is False
        assert closed["kbIds"] == []

        stub.calls.clear()
        again = _post(client, "好的", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    # 上下文已清空："好的"回到首轮寒暄短路（不调模型、不带旧历史）
    assert stub.calls == []
    assert again["handoff"] is False

    conv = db_session.get(Conversation, conv_id)
    db_session.refresh(conv)
    assert conv.status == "open" and conv.context_reset_at is not None
    # 历史消息不删（审计要留痕）
    assert db_session.query(Message).filter(Message.conversation_id == conv_id).count() >= 4


def test_close_request_matches_only_explicit_phrases() -> None:
    for text in ("结束咨询", "结束会话", "不聊了", "先这样吧", "没事了。"):
        assert ai_guard.is_close_request(text) is True
    for text in ("怎么结束会话", "结束会话后还能再问吗", "不聊了是什么意思", "怎么交单"):
        assert ai_guard.is_close_request(text) is False


def test_web_close_endpoint_rotates_id(client, db_session, live_llm) -> None:
    stub = StubModel(answer="交单在用户端交单中心完成。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么交单").json()["data"]
    finally:
        clear_chat_model()
    conv_id = first["conversationId"]

    resp = client.post("/api/chat/close", json={"conversationId": conv_id})
    body = resp.json()
    assert resp.status_code == 200 and body["code"] == 0
    assert body["data"]["closed"] is True
    assert body["data"]["conversationId"] != conv_id

    conv = db_session.get(Conversation, conv_id)
    db_session.refresh(conv)
    assert conv.context_reset_at is not None and conv.status == "open"


def test_web_close_endpoint_rejects_foreign_conversation(client, db_session) -> None:
    when = now_cn()
    db_session.add(
        Conversation(
            id="conv_foreign_1",
            channel="web",
            channel_user_id="other",
            campaign_id="c",
            status="open",
            client_ip_hash="f" * 32,
            created_at=when,
            last_message_at=when,
        )
    )
    db_session.commit()

    resp = client.post("/api/chat/close", json={"conversationId": "conv_foreign_1"})
    assert resp.status_code == 403
    assert resp.json()["code"] == 6403

    conv = db_session.get(Conversation, "conv_foreign_1")
    db_session.refresh(conv)
    assert conv.context_reset_at is None  # 别人的会话一点没动


def test_internal_close_requires_hmac(client, db_session) -> None:
    when = now_cn()
    db_session.add(
        Conversation(
            id="conv_int_1",
            channel="web",
            channel_user_id="x",
            campaign_id="c",
            status="handoff",
            client_ip_hash="h",
            created_at=when,
            last_message_at=when,
        )
    )
    db_session.commit()

    path = "/internal/v1/conversations/conv_int_1/close"
    assert client.post(path).status_code == 401

    headers = sign_internal("POST", path, body=b"")
    resp = client.post(path, headers=headers)
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["closed"] is True

    conv = db_session.get(Conversation, "conv_int_1")
    db_session.refresh(conv)
    assert conv.status == "open" and conv.context_reset_at is not None


def test_all_close_paths_share_one_service(client, db_session, live_llm, monkeypatch) -> None:
    """四条结束路径都必须调用同一个 `reset_conversation_to_ai`（理由打标不同而已）。"""
    from app.api import chat as chat_api
    from app.services import conversation_state, wecom_kf_flow
    from tests.test_wecom_kf import StubKfClient, _seed_handoff

    calls: list[str] = []
    original = conversation_state.reset_conversation_to_ai

    def recorder(*args, **kwargs):
        calls.append(kwargs.get("reason", ""))
        return original(*args, **kwargs)

    for module in (conversation_state, chat_api, wecom_kf_flow):
        monkeypatch.setattr(module, "reset_conversation_to_ai", recorder, raising=False)

    from app.services import ai_chat

    monkeypatch.setattr(ai_chat, "reset_conversation_to_ai", recorder)

    stub = StubModel(answer="那就先在用户端注册哈。")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        _post(client, "结束会话", conversation_id=first["conversationId"])
        client.post("/api/chat/close", json={"conversationId": first["conversationId"]})
    finally:
        clear_chat_model()

    path = f"/internal/v1/conversations/{first['conversationId']}/close"
    client.post(path, headers=sign_internal("POST", path, body=b""))

    session, _conv_id, now = _seed_handoff([(7201, 3)])
    try:
        wecom_kf_flow.reclaim_idle_handoffs(session, StubKfClient(), now=now)
    finally:
        session.close()

    assert calls == ["web_close_keyword", "web_close_button", "internal_close", "idle_timeout"]


# ---------------------------------------------------------------- 上下文 TTL / 重新开始
def test_context_ttl_boundary_keeps_1799_drops_1801(db_session, monkeypatch) -> None:
    from datetime import timedelta

    from app.core.config import get_settings
    from app.services.ai_chat import recent_history

    monkeypatch.setenv("CHAT_CONTEXT_TTL_SECONDS", "1800")
    get_settings.cache_clear()
    now = now_cn()
    conv_id = "conv_ttl_1"
    db_session.add(
        Conversation(
            id=conv_id,
            channel="web",
            channel_user_id="x",
            campaign_id="c",
            status="open",
            client_ip_hash="",
            created_at=now,
            last_message_at=now,
        )
    )
    for name, ago in (("keep-1799", 1799), ("drop-1801", 1801)):
        db_session.add(
            Message(
                id=f"msg_{name}",
                conversation_id=conv_id,
                channel="web",
                direction="inbound",
                provider_msg_id=name,
                content=name,
                occurred_at=now - timedelta(seconds=ago),
                created_at=now,
            )
        )
    db_session.commit()
    try:
        contents = [c for _, c in recent_history(db_session, conv_id, "web")]
        assert contents == ["keep-1799"]
    finally:
        get_settings.cache_clear()


def test_ttl_expired_next_message_is_first_turn(client, db_session, live_llm) -> None:
    """超过 TTL 后的第一条消息按新会话处理：不带旧历史，寒暄照常短路。"""
    from datetime import timedelta

    stub = StubModel(answer="不该被调用")
    override_chat_model(stub)
    try:
        first = _post(client, "怎么注册入驻").json()["data"]
        conv_id = first["conversationId"]
        db_session.query(Message).filter(Message.conversation_id == conv_id).update(
            {Message.occurred_at: now_cn() - timedelta(seconds=1801)}
        )
        db_session.commit()

        stub.calls.clear()
        again = _post(client, "好的", conversation_id=conv_id).json()["data"]
    finally:
        clear_chat_model()

    assert stub.calls == []  # 历史已过期 → 首轮寒暄短路（不调模型、无旧上下文）
    assert again["handoff"] is False


def test_restart_button_uses_real_first_turn_not_fake_assistant(client) -> None:
    html = client.get("/p/test-p1?ch=douyin").text
    assert 'id="aiChatRestart"' in html
    assert "重新开始" in html
    # 文案层面不再引导用户"发文字结束会话"
    assert "结束咨询" not in html

    js = client.get("/static/chat.js").text
    assert "已为您开启新对话，请问有什么可以帮您？" in js
    assert "ai-system" in js  # 系统提示是独立样式，不伪装成 assistant 气泡
    assert "send('你好')" in js  # 欢迎语由真实的普通首轮请求产生
    assert "/api/chat/close" in js

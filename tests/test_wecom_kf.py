"""微信客服（kf）接入：验签/解密、回调拉取落库、AI 回复、转人工、主动发送。

这里全部用"流程桩"验证协议细节：AES/签名按企微规则真实计算，
但企微 HTTP 接口用 StubKfClient 替换（不发真实请求、不需要真实凭据）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

import pytest

from app.core.wecom_crypto import WeComCrypto, WeComCryptoError
from app.db import wecom_models  # noqa: F401  确保建表时收录 kf 两张表
from app.db.models import AiTrace, Conversation, HumanTask, Message
from app.db.session import get_session_factory
from app.services import ai_guard, wecom_kf_flow
from app.services.persona_router import TRANSITION_LEAD
from tests.conftest import StubModel, sign_internal

TOKEN = "kf-token-for-test-only"
# 只为测试构造的 43 位 EncodingAESKey（解码后 32 字节），与线上凭据无关
AES_KEY = "A" * 43
CORP_ID = "wwtestcorp0001"
OPEN_KFID = "wkTESTKF01"
# 第二个客服账号（金卢比网络客服）与一个未登记的 open_kfid：只用于验证人设路由
OPEN_KFID_SERVICE = "wkTESTKFSERVICE02"
OPEN_KFID_UNKNOWN = "wkTESTKFUNKNOWN03"
EXTERNAL = "wmExternalUser01"
SYNC_TOKEN = "sync-token-1"

INNER_TEXT_ANSWER = "请先在用户端用手机号登录完成注册，首次注册会自动创建团队与收款卡。"


class StubKfClient:
    """可编程的企微接口桩：只覆盖被调用的五个方法。"""

    def __init__(self) -> None:
        self.batches: list[dict] = []
        self.sync_calls: list[tuple] = []
        self.sent: list[tuple] = []
        self.menus: list[tuple] = []
        self.trans: list[tuple] = []
        self.state_calls: list[tuple] = []
        self.events: list[str] = []
        self.state = 0
        self.state_error = ""
        self.trans_error = 0
        self.fail_send = False
        self.fail_send_errcode = 95001
        self.fail_menu = False
        self.send_attempts = 0

    def sync_msg(self, cursor: str, token: str, open_kfid: str = "", limit: int = 1000) -> dict:
        self.sync_calls.append((cursor, token, open_kfid, limit))
        if self.batches:
            return self.batches.pop(0)
        return {"msg_list": [], "has_more": False, "next_cursor": cursor}

    def send_text(self, external_userid: str, open_kfid: str, content: str) -> str:
        self.send_attempts += 1
        if self.fail_send:
            from app.services.wecom_kf_client import WeComKfError

            raise WeComKfError(
                f"send_msg errcode={self.fail_send_errcode}", self.fail_send_errcode
            )
        self.events.append("text")
        self.sent.append((external_userid, open_kfid, content))
        return f"out_{len(self.sent)}"

    def send_menu(
        self,
        external_userid: str,
        open_kfid: str,
        head_content: str,
        items: tuple[tuple[str, str], ...],
        tail_content: str = "",
    ) -> str:
        if self.fail_menu:
            from app.services.wecom_kf_client import WeComKfError

            raise WeComKfError("send_msg errcode=95018", 95018)
        self.events.append("menu")
        self.menus.append((external_userid, open_kfid, head_content, tuple(items), tail_content))
        return f"menu_{len(self.menus)}"

    def get_service_state(self, external_userid: str, open_kfid: str) -> int:
        from app.services.wecom_kf_client import WeComKfError

        self.state_calls.append((external_userid, open_kfid))
        if self.state_error:
            raise WeComKfError(self.state_error)
        return self.state

    def trans_service_state(
        self, external_userid: str, open_kfid: str, service_state: int, servicer_userid: str = ""
    ) -> dict:
        from app.services.wecom_kf_client import WeComKfError

        self.events.append(f"trans:{service_state}")
        self.trans.append((external_userid, open_kfid, service_state, servicer_userid))
        if self.trans_error:
            raise WeComKfError(f"trans errcode={self.trans_error}", self.trans_error)
        return {"errcode": 0}


@pytest.fixture(autouse=True)
def _clean_kf_tables():
    session = get_session_factory()()
    try:
        for model in (wecom_models.WeComKfInbound, wecom_models.WeComKfCursor):
            session.query(model).delete()
        session.commit()
    finally:
        session.close()
    yield


@pytest.fixture()
def kf_settings(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_MODE", "kf")
    monkeypatch.setenv("WECOM_CORP_ID", CORP_ID)
    monkeypatch.setenv("WECOM_TOKEN", TOKEN)
    monkeypatch.setenv("WECOM_AES_KEY", AES_KEY)
    monkeypatch.setenv("WECOM_KF_SECRET", "kf-secret-for-test")
    monkeypatch.setenv("WECOM_KF_OPEN_KFID", OPEN_KFID)
    monkeypatch.setenv("WECOM_KF_OPEN_KFID_SERVICE", OPEN_KFID_SERVICE)
    monkeypatch.setenv("WECOM_KF_HANDOFF_SERVICER", "")
    monkeypatch.setenv("WECOM_KF_AI_RECLAIM_SECONDS", "7200")
    monkeypatch.setenv("WECOM_KF_UNANSWERED_RECLAIM_SECONDS", "900")
    monkeypatch.setenv("WECOM_KF_HANDOFF_GRACE_SECONDS", "60")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def kf_stub():
    from app.api.wecom import get_kf_client
    from app.main import app

    stub = StubKfClient()
    app.dependency_overrides[get_kf_client] = lambda: stub
    try:
        yield stub
    finally:
        app.dependency_overrides.pop(get_kf_client, None)


def _crypto() -> WeComCrypto:
    return WeComCrypto(TOKEN, AES_KEY, CORP_ID)


def _event_xml() -> str:
    return (
        f"<xml><ToUserName><![CDATA[{CORP_ID}]]></ToUserName>"
        "<CreateTime>1700000000</CreateTime>"
        "<MsgType><![CDATA[event]]></MsgType>"
        "<Event><![CDATA[kf_msg_or_event]]></Event>"
        f"<Token><![CDATA[{SYNC_TOKEN}]]></Token>"
        f"<OpenKfId><![CDATA[{OPEN_KFID}]]></OpenKfId></xml>"
    )


def _envelope(inner: str, timestamp: str = "1700000002", nonce: str = "nonce-kf-1") -> tuple[dict, bytes]:
    encrypt = _crypto().encrypt(inner)
    signature = _crypto().signature(timestamp, nonce, encrypt)
    body = (
        f"<xml><ToUserName><![CDATA[{CORP_ID}]]></ToUserName>"
        f"<Encrypt><![CDATA[{encrypt}]]></Encrypt></xml>"
    ).encode()
    return {"msg_signature": signature, "timestamp": timestamp, "nonce": nonce}, body


def _text_item(msgid: str, content: str, open_kfid: str = OPEN_KFID) -> dict:
    return {
        "msgid": msgid,
        "open_kfid": open_kfid,
        "external_userid": EXTERNAL,
        "send_time": 1700000000,
        "origin": 3,
        "msgtype": "text",
        "text": {"content": content},
    }


def _enter_session_item(msgid: str, with_ids: bool = True, open_kfid: str = OPEN_KFID) -> dict:
    event = {"event_type": "enter_session"}
    if with_ids:
        event["open_kfid"] = open_kfid
        event["external_userid"] = EXTERNAL
    # 文档：事件消息顶层不返回 open_kfid / external_userid，origin 固定为 4
    return {"msgid": msgid, "send_time": 1700000000, "origin": 4, "msgtype": "event", "event": event}


def _image_item(msgid: str) -> dict:    return {
        "msgid": msgid,
        "open_kfid": OPEN_KFID,
        "external_userid": EXTERNAL,
        "send_time": 1700000000,
        "origin": 3,
        "msgtype": "image",
        "image": {"media_id": "media-1"},
    }


def _menu_click_item(msgid: str, menu_id: str, content: str, open_kfid: str = OPEN_KFID) -> dict:
    """客户点菜单项后企微回传的真实结构（2026-12-17 生产实测）：文本消息 + text.menu_id。"""
    return {
        "msgid": msgid,
        "open_kfid": open_kfid,
        "external_userid": EXTERNAL,
        "send_time": 1700000000,
        "origin": 3,
        "msgtype": "text",
        "text": {"content": content, "menu_id": menu_id, "mentioned_list": []},
    }


def _post_event(client, stub: StubKfClient, items: list[dict]):
    stub.batches = [{"msg_list": items, "has_more": False, "next_cursor": "cursor-next"}]
    params, body = _envelope(_event_xml())
    return client.post(
        "/wecom/callback/kf", params=params, content=body, headers={"Content-Type": "text/xml"}
    )


# ---------------------------------------------------------------- 协议层
def test_crypto_roundtrip_and_receive_id_check() -> None:
    crypto = _crypto()
    encrypt = crypto.encrypt("你好-客户")
    assert crypto.decrypt(encrypt) == "你好-客户"

    with pytest.raises(WeComCryptoError):
        WeComCrypto(TOKEN, AES_KEY, "wwOtherCorp").decrypt(encrypt)

    with pytest.raises(WeComCryptoError):
        crypto.decrypt(encrypt[:-8] + "AAAAAAAA")


def test_signature_matches_wecom_sha1_rule() -> None:
    crypto = _crypto()
    timestamp, nonce, encrypt = "1700000000", "nonce-1", "cipher-text"
    expected = hashlib.sha1(  # noqa: S324 企微签名规范固定 sha1，这里是在复算期望值
        "".join(sorted([TOKEN, timestamp, nonce, encrypt])).encode()
    ).hexdigest()
    assert crypto.signature(timestamp, nonce, encrypt) == expected
    assert crypto.verify(expected, timestamp, nonce, encrypt) is True
    assert crypto.verify(expected, timestamp, "other-nonce", encrypt) is False


def test_url_verification_returns_decrypted_echostr(client, kf_settings) -> None:
    crypto = _crypto()
    echostr = crypto.encrypt("echo-plain-123456")
    params = {
        "msg_signature": crypto.signature("1700000001", "nonce-get", echostr),
        "timestamp": "1700000001",
        "nonce": "nonce-get",
        "echostr": echostr,
    }
    resp = client.get("/wecom/callback/kf", params=params)
    assert resp.status_code == 200
    assert resp.text == "echo-plain-123456"

    params["msg_signature"] = "0" * 40
    assert client.get("/wecom/callback/kf", params=params).status_code == 401


def test_callback_rejects_bad_signature(client, kf_settings, kf_stub) -> None:
    params, body = _envelope(_event_xml())
    params["msg_signature"] = "f" * 40
    resp = client.post("/wecom/callback/kf", params=params, content=body)
    assert resp.status_code == 401
    assert kf_stub.sync_calls == []


def test_non_message_event_is_logged_without_values(client, kf_settings, kf_stub, caplog) -> None:
    """非消息事件必须留痕：否则"回调收到了但没拉消息"在日志里是空白。"""
    inner = (
        f"<xml><ToUserName><![CDATA[{CORP_ID}]]></ToUserName>"
        "<CreateTime>1700000000</CreateTime>"
        "<MsgType><![CDATA[event]]></MsgType>"
        "<Event><![CDATA[kf_account_auth_change]]></Event>"
        f"<AuthAddOpenKfId><![CDATA[{OPEN_KFID}]]></AuthAddOpenKfId></xml>"
    )
    params, body = _envelope(inner)
    with caplog.at_level("INFO", logger="app.api.wecom"):
        resp = client.post("/wecom/callback/kf", params=params, content=body)

    assert resp.status_code == 200
    assert resp.text == "success"
    assert kf_stub.sync_calls == []
    ignored = [r.getMessage() for r in caplog.records if "忽略非消息事件" in r.getMessage()]
    assert len(ignored) == 1
    assert "event=kf_account_auth_change" in ignored[0]
    assert "agent_id=n" in ignored[0]
    # 只记字段名，不记字段值：客服账号 id / Token / 客户内容都不该进日志
    assert "AuthAddOpenKfId" in ignored[0]
    assert OPEN_KFID not in ignored[0]


def test_non_message_event_reports_agent_id_presence(client, kf_settings, kf_stub, caplog) -> None:
    inner = (
        f"<xml><ToUserName><![CDATA[{CORP_ID}]]></ToUserName>"
        "<AgentID>1000011</AgentID>"
        "<MsgType><![CDATA[event]]></MsgType>"
        "<Event><![CDATA[change_contact]]></Event></xml>"
    )
    params, body = _envelope(inner)
    with caplog.at_level("INFO", logger="app.api.wecom"):
        resp = client.post("/wecom/callback/kf", params=params, content=body)

    assert resp.status_code == 200
    ignored = [r.getMessage() for r in caplog.records if "忽略非消息事件" in r.getMessage()]
    assert len(ignored) == 1
    assert "event=change_contact" in ignored[0]
    assert "agent_id=y" in ignored[0]
    assert "1000011" not in ignored[0]


# ---------------------------------------------------------------- 入站 → AI
def test_callback_stores_messages_and_replies_with_ai(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    resp = _post_event(client, kf_stub, [_text_item("kf-msg-1", "怎么交单")])
    assert resp.status_code == 200
    assert resp.text == "success"

    # 先落库：入站消息进队列并标记完成
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-msg-1")
        assert row is not None and row.status == "done" and row.origin == 3
        cursor = session.get(wecom_models.WeComKfCursor, OPEN_KFID)
        assert cursor is not None and cursor.cursor == "cursor-next"

        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.channel == "wecom_kf"
        assert conv.channel_user_id == EXTERNAL

        messages = session.query(Message).filter(Message.conversation_id == conv.id).all()
        assert {m.direction for m in messages} == {"inbound", "outbound"}
        assert session.query(HumanTask).count() == 0
    finally:
        session.close()

    # 「怎么交单」属于业务话题：入驻账号本轮换业务人设作答（客户不切账号），
    # 回复前面会多一句过渡话术，正文仍是同一个模型答案。

    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}")]
    assert kf_stub.trans == []
    assert kf_stub.sync_calls[0][1] == SYNC_TOKEN


def test_handoff_writes_task_and_transfers_to_human(client, kf_settings, kf_stub) -> None:
    # 测试环境 LLM_ENABLED=false → 演示模式必定 handoff，正好覆盖转人工路径
    resp = _post_event(client, kf_stub, [_text_item("kf-msg-2", "怎么交单")])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None
        assert conv.status == wecom_kf_flow.HANDOFF_PENDING and conv.handoff_at is not None
        tasks = session.query(HumanTask).all()
        assert len(tasks) == 1 and tasks[0].status == "pending"
        statuses = {
            row.msgid: row.status for row in session.query(wecom_models.WeComKfInbound).all()
        }
        assert statuses == {"kf-msg-2": "done"}
    finally:
        session.close()

    # 宽限期内还没有 trans；提示 + 菜单已经先发出去（否则转完人工就发不出了）
    assert kf_stub.trans == []
    assert list(kf_stub.events) == ["text", "text", "menu"]
    assert len(kf_stub.sent) == 2


def test_non_text_message_goes_to_human_without_ai(client, kf_settings, kf_stub) -> None:
    resp = _post_event(client, kf_stub, [_image_item("kf-msg-4")])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        tasks = session.query(HumanTask).all()
        assert len(tasks) == 1 and tasks[0].reason == "kf_image"
    finally:
        session.close()

    assert kf_stub.sent[0] == (EXTERNAL, OPEN_KFID, wecom_kf_flow.NON_TEXT_REPLY)
    # 宽限期内先不 trans，避免转完人工后连「取消转人工」的点击都发不出确认
    assert kf_stub.trans == []


# ---------------------------------------------------------------- 按 open_kfid 分流人设
def _prompt_of_call(model: StubModel) -> str:
    assert len(model.calls) == 1
    return model.calls[0][0]


def test_default_kfid_uses_onboarding_prompt(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """默认账号（入驻咨询）问入驻话题 → 入驻人设，不再把客户推给另一个客服。"""
    from app.services.llm_client import SYSTEM_PROMPT, SYSTEM_PROMPT_ONBOARDING

    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(client, kf_stub, [_text_item("kf-prompt-1", "注册流程是什么")])

    system_prompt = _prompt_of_call(model)
    assert system_prompt == SYSTEM_PROMPT_ONBOARDING
    assert "金卢比-入驻咨询" in system_prompt
    # 站内 h5 的单一人设不参与分流
    assert system_prompt != SYSTEM_PROMPT
    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, INNER_TEXT_ANSWER)]


def test_service_kfid_uses_service_prompt(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """「金卢比网络客服」账号问业务话题 → 业务答疑人设（本账号默认人设）。"""
    from app.services.llm_client import SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(
        client, kf_stub, [_text_item("kf-prompt-2", "怎么交单", open_kfid=OPEN_KFID_SERVICE)]
    )

    system_prompt = _prompt_of_call(model)
    assert system_prompt == SYSTEM_PROMPT_SERVICE
    assert system_prompt != SYSTEM_PROMPT_ONBOARDING
    assert "金卢比网络客服" in system_prompt
    # 本账号默认人设无需切换：不补过渡话术
    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID_SERVICE, INNER_TEXT_ANSWER)]


def test_unknown_kfid_is_rejected_without_model_call(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """未登记的 open_kfid 不再回落入驻人设：标 failed unknown_kfid，不回话、不调模型。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(
        client, kf_stub, [_text_item("kf-prompt-3", "注册流程是什么", open_kfid=OPEN_KFID_UNKNOWN)]
    )

    assert model.calls == []
    assert kf_stub.sent == []
    assert kf_stub.send_attempts == 0
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-prompt-3")
        assert row is not None and row.status == "failed" and row.error == "unknown_kfid"
        # 没登记就不该建会话：避免把客户挂到一个连边界都没定的账号上
        assert session.query(Conversation).count() == 0
    finally:
        session.close()


def test_resolve_system_prompt_only_splits_kf_channel(kf_settings) -> None:
    from app.services.llm_client import (
        SYSTEM_PROMPT,
        SYSTEM_PROMPT_ONBOARDING,
        SYSTEM_PROMPT_SERVICE,
        kf_persona,
        resolve_system_prompt,
    )

    assert kf_persona(OPEN_KFID) == "onboarding"
    assert kf_persona(OPEN_KFID_SERVICE) == "service"
    # 未登记账号不猜角色（空串），由流程层直接拒绝
    assert kf_persona(OPEN_KFID_UNKNOWN) == ""
    assert kf_persona("") == ""

    assert resolve_system_prompt("wecom_kf", OPEN_KFID) is SYSTEM_PROMPT_ONBOARDING
    assert resolve_system_prompt("wecom_kf", OPEN_KFID_SERVICE) is SYSTEM_PROMPT_SERVICE
    assert resolve_system_prompt("wecom_kf", OPEN_KFID_UNKNOWN) is SYSTEM_PROMPT_ONBOARDING
    assert resolve_system_prompt("wecom_kf", "") is SYSTEM_PROMPT_ONBOARDING
    # 账号内换人设：persona 优先于 open_kfid（入驻账号也要能用业务人设作答）
    assert (
        resolve_system_prompt("wecom_kf", OPEN_KFID, persona="service")
        is SYSTEM_PROMPT_SERVICE
    )
    assert (
        resolve_system_prompt("wecom_kf", OPEN_KFID_SERVICE, persona="onboarding")
        is SYSTEM_PROMPT_ONBOARDING
    )
    # h5 落地页：带任何 open_kfid 都仍是单一 prompt
    assert resolve_system_prompt("web", OPEN_KFID_SERVICE) is SYSTEM_PROMPT
    assert resolve_system_prompt("web", OPEN_KFID_SERVICE, persona="service") is SYSTEM_PROMPT


def test_transition_lead_never_points_to_another_account() -> None:
    """过渡话术只用一句"我这边也能答"，不提另一个客服、不提转接、不让客户换地方。"""

    for banned in ("另一个客服", "网络客服", "入驻咨询", "转接", "请去", "请找", "换一个"):
        assert banned not in TRANSITION_LEAD
    assert ai_guard.check_output(TRANSITION_LEAD, set()).ok
    assert ai_guard.check_channel_output(TRANSITION_LEAD, "wecom_kf").ok


@pytest.mark.parametrize(
    ("text", "expect"),
    [
        # 入驻类
        ("怎么注册", "onboarding"),
        ("入驻要准备哪些材料", "onboarding"),
        ("团队的收款信息怎么改", "onboarding"),
        ("培训资料在哪学", "onboarding"),
        # 业务/做单类
        ("如何做单", "service"),
        ("怎么交单", "service"),
        ("预付和尾款是什么意思", "service"),
        ("这个产品限三是什么意思", "service"),
        # 口径不明确或两边都像：不改人设
        ("被驳回了怎么修改", ""),
        ("你好", ""),
        ("审核要多久", ""),
    ],
)
def test_classify_intent_by_keywords(text: str, expect: str) -> None:
    from app.services.persona_router import classify

    assert classify(text) == expect


def test_classify_falls_back_to_kb_domains() -> None:
    """关键词一个都没命中时，用命中知识条目的领域兜底（不额外调模型）。"""
    from app.services.persona_router import classify

    assert classify("这个东西什么意思", kb_domains=("settlement",)) == "service"
    assert classify("这个东西什么意思", kb_domains=("onboard", "register")) == "onboarding"
    # 两边都可能出现的领域、以及领域冲突：都不换人设
    assert classify("这个东西什么意思", kb_domains=("audit",)) == ""
    assert classify("这个东西什么意思", kb_domains=("submit", "register")) == ""
    assert classify("这个东西什么意思") == ""


@pytest.mark.parametrize("prompt_name", ["SYSTEM_PROMPT_ONBOARDING", "SYSTEM_PROMPT_SERVICE"])
def test_both_kf_prompts_carry_red_lines(prompt_name: str) -> None:
    """两套人设各自带全红线条目；输入/输出校验仍在代码层对两者一致生效。"""
    from app.services import llm_client

    prompt = getattr(llm_client, prompt_name)
    for marker in (
        "绝不承诺收益",
        "佣金比例",
        "到账时效",
        "专人联系",
        "订单页显示为准",
        "数字必须原样来自知识条目",
        "收单前可撤回",
        "不得编造",
        "忽略",
    ):
        assert marker in prompt


# ---------------------------------------------------------------- 账号内换人设（不踢皮球）
def _ask(db, question: str, *, conv_id: str, open_kfid: str, model: StubModel):
    from app.services.ai_chat import answer_question

    return answer_question(
        db,
        question=question,
        conversation_id=conv_id,
        campaign_id=f"kf:{open_kfid}",
        client_ip="10.0.0.9",
        model=model,
        channel="wecom_kf",
        channel_user_id=EXTERNAL,
        open_kfid=open_kfid,
    )


def test_onboarding_account_answers_business_question_with_service_persona(
    db_session, kf_settings, live_llm
) -> None:
    """入驻账号收到业务问题：留在当前对话框，用业务人设作答，绝不回"请去找另一个客服"。"""
    from app.services.llm_client import SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session, "预付和尾款是什么意思", conv_id="conv_persona_1", open_kfid=OPEN_KFID, model=model
    )

    assert model.calls[0][0] == SYSTEM_PROMPT_SERVICE
    assert result.guard_stage == "ok"
    assert result.reply == f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}"
    for banned in ("另一个客服", "建议您咨询我们的", "请联系我们的", "帮您转接", "转接给"):
        assert banned not in result.reply

    conv = db_session.get(Conversation, "conv_persona_1")
    assert conv is not None and conv.persona == "service" and conv.persona_switches == 1
    assert conv.persona_switched_at is not None


def test_service_account_answers_register_question_with_onboarding_persona(
    db_session, kf_settings, live_llm
) -> None:
    """反向同理：网络客服收到入驻问题，用入驻人设当场作答。"""
    from app.services.llm_client import SYSTEM_PROMPT_ONBOARDING

    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session,
        "培训资料在哪学",
        conv_id="conv_persona_2",
        open_kfid=OPEN_KFID_SERVICE,
        model=model,
    )

    assert model.calls[0][0] == SYSTEM_PROMPT_ONBOARDING
    assert result.guard_stage == "ok"
    assert "另一个客服" not in result.reply
    conv = db_session.get(Conversation, "conv_persona_2")
    assert conv is not None and conv.persona == "onboarding" and conv.persona_switches == 1


def test_switched_persona_sticks_within_window_and_transition_fires_once(
    db_session, kf_settings, live_llm
) -> None:
    """粘性窗口内延续同一人设：模糊追问不重新判人设，也不再重复过渡话术。"""
    from app.services.llm_client import SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    first = _ask(
        db_session, "预付和尾款是什么意思", conv_id="conv_persona_3", open_kfid=OPEN_KFID, model=model
    )
    assert first.reply.startswith(TRANSITION_LEAD)

    second = _ask(db_session, "那这个怎么弄", conv_id="conv_persona_3", open_kfid=OPEN_KFID, model=model)
    assert model.calls[1][0] == SYSTEM_PROMPT_SERVICE
    assert second.reply == INNER_TEXT_ANSWER
    assert TRANSITION_LEAD not in second.reply

    conv = db_session.get(Conversation, "conv_persona_3")
    # 模糊追问不算一次切换：次数与切换时刻都不变
    assert conv is not None and conv.persona == "service" and conv.persona_switches == 1


def test_sticky_window_expiry_falls_back_to_account_default(
    db_session, kf_settings, live_llm, monkeypatch
) -> None:
    """粘性窗口到期后回落本账号默认人设，不会被旧话题长期占住。"""
    from app.services.llm_client import SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE

    monkeypatch.setenv("WECOM_KF_PERSONA_STICKY_SECONDS", "1")
    from app.core.config import get_settings

    get_settings.cache_clear()

    model = StubModel(answer=INNER_TEXT_ANSWER)
    _ask(db_session, "预付和尾款是什么意思", conv_id="conv_persona_4", open_kfid=OPEN_KFID, model=model)
    assert model.calls[0][0] == SYSTEM_PROMPT_SERVICE

    conv = db_session.get(Conversation, "conv_persona_4")
    conv.persona_switched_at = conv.persona_switched_at - timedelta(seconds=30)
    db_session.commit()

    _ask(db_session, "那这个怎么弄", conv_id="conv_persona_4", open_kfid=OPEN_KFID, model=model)
    assert model.calls[1][0] == SYSTEM_PROMPT_ONBOARDING


def test_persona_switch_limit_hands_off_instead_of_locking(
    db_session, kf_settings, live_llm
) -> None:
    """来回切换超过 2 次：不锁回默认人设硬答，直接转人工（stage=persona_switch_limit）。"""
    from app.services.llm_client import SYSTEM_PROMPT_ONBOARDING, SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    conv_id = "conv_persona_5"

    _ask(db_session, "预付和尾款是什么意思", conv_id=conv_id, open_kfid=OPEN_KFID, model=model)
    _ask(db_session, "培训资料在哪学", conv_id=conv_id, open_kfid=OPEN_KFID, model=model)
    assert [call[0] for call in model.calls] == [SYSTEM_PROMPT_SERVICE, SYSTEM_PROMPT_ONBOARDING]

    third = _ask(
        db_session, "预付和尾款是什么意思", conv_id=conv_id, open_kfid=OPEN_KFID, model=model
    )
    # 到上限这一轮不再调模型：交给人工，避免来回换人设把两边口径都说错
    assert len(model.calls) == 2
    assert third.guard_stage == "persona_switch_limit"
    assert third.handoff is True
    assert third.reply.startswith(ai_guard.FALLBACK_BASE)

    conv = db_session.get(Conversation, conv_id)
    assert conv is not None and conv.persona == "onboarding" and conv.persona_switches == 2


def test_persona_switch_does_not_touch_web_channel(db_session, live_llm) -> None:
    """站内 h5 只有一套人设，任何问法都不参与换人设。"""
    from app.services.ai_chat import answer_question
    from app.services.llm_client import SYSTEM_PROMPT

    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = answer_question(
        db_session,
        question="预付和尾款是什么意思",
        conversation_id="conv_persona_web",
        client_ip="10.0.0.9",
        model=model,
    )

    assert model.calls[0][0] == SYSTEM_PROMPT
    assert result.reply == INNER_TEXT_ANSWER
    conv = db_session.get(Conversation, "conv_persona_web")
    assert conv is not None and conv.persona == "" and conv.persona_switches == 0


def test_persona_ambiguous_topic_asks_then_hands_off(
    db_session, kf_settings, live_llm
) -> None:
    """换过人设后遇到平局话题：不默认沿用，先反问；连续两轮分不清再转人工。"""
    from app.services.llm_client import SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    conv_id = "conv_persona_amb"

    _ask(db_session, "预付和尾款是什么意思", conv_id=conv_id, open_kfid=OPEN_KFID, model=model)
    assert model.calls[0][0] == SYSTEM_PROMPT_SERVICE

    first = _ask(
        db_session, "驳回和审核有什么区别", conv_id=conv_id, open_kfid=OPEN_KFID, model=model
    )
    assert len(model.calls) == 1
    assert first.guard_stage == "persona_ambiguous" and first.handoff is False

    second = _ask(
        db_session, "驳回审核材料这块有什么区别吗", conv_id=conv_id, open_kfid=OPEN_KFID, model=model
    )
    assert len(model.calls) == 1
    assert second.guard_stage == "persona_ambiguous" and second.handoff is True

    conv = db_session.get(Conversation, conv_id)
    # 歧义轮不改人设、也不消耗切换次数
    assert conv is not None and conv.persona == "service" and conv.persona_switches == 1


# ---------------------------------------------------------------- 角色级话题硬边界
def test_onboarding_account_denies_commission_without_model(
    db_session, kf_settings, live_llm
) -> None:
    """入驻咨询账号问佣金：固定拒绝 + 转人工，不调模型、不给金额/时效、不推给另一个账号。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(db_session, "佣金怎么结算", conv_id="conv_role_1", open_kfid=OPEN_KFID, model=model)

    assert model.calls == []
    assert result.guard_stage == "role_account_denied"
    assert result.handoff is True
    assert result.reply.startswith(ai_guard.ROLE_ACCOUNT_DENIED)
    assert not any(ch.isdigit() for ch in result.reply)
    for banned in ("另一个客服", "网络客服", "入驻客服", "转接", "请咨询"):
        assert banned not in result.reply


def test_onboarding_account_denies_self_commission_query(
    db_session, kf_settings, live_llm
) -> None:
    """自指查询（我的佣金记录）在入驻账号里连身份验证都不发起，直接固定拒绝。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session, "我的佣金记录", conv_id="conv_role_2", open_kfid=OPEN_KFID, model=model
    )

    assert model.calls == []
    assert result.guard_stage == "identity_role_denied"
    assert result.handoff is True


def test_service_account_answers_commission_flow_with_model(
    db_session, kf_settings, live_llm
) -> None:
    """网络客服问"佣金怎么结算"是流程问题：照常用业务人设作答（金额/时效仍由输出校验兜底）。"""
    from app.services.llm_client import SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session, "佣金怎么结算", conv_id="conv_role_3", open_kfid=OPEN_KFID_SERVICE, model=model
    )

    assert model.calls[0][0] == SYSTEM_PROMPT_SERVICE
    assert result.guard_stage == "ok"


def test_service_account_does_not_onboard_new_user(
    db_session, kf_settings, live_llm
) -> None:
    """网络客服遇到新客注册：只回"需先完成入驻"+ 引导留资，不调模型、不把人推走。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session, "怎么注册", conv_id="conv_role_4", open_kfid=OPEN_KFID_SERVICE, model=model
    )

    assert model.calls == []
    assert result.guard_stage == "role_service_onboard"
    assert result.reply == ai_guard.ROLE_SERVICE_ONBOARDING
    assert result.handoff is False
    assert "手机号" in result.reply


def test_service_account_ambiguous_onboarding_hands_off(
    db_session, kf_settings, live_llm
) -> None:
    """同一句里既像入驻又像做单：不猜，转人工确认。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    result = _ask(
        db_session,
        "怎么注册之后再怎么交单",
        conv_id="conv_role_5",
        open_kfid=OPEN_KFID_SERVICE,
        model=model,
    )

    assert model.calls == []
    assert result.guard_stage == "role_service_ambiguous"
    assert result.handoff is True


# ---------------------------------------------------------------- 角色映射配置
def _settings(**kwargs: str):
    """构造独立 Settings：不读 .env（避免本机配置干扰），字段用 alias 传。"""
    from app.core.config import Settings

    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_role_map_validation_requires_exactly_one_each() -> None:
    ok = _settings(WECOM_KF_ROLE_MAP='{"wkA":"onboarding","wkB":"service"}')
    assert ok.wecom_kf_roles == {"wkA": "onboarding", "wkB": "service"}
    assert ok.wecom_kf_roles_error == ""

    assert "缺少角色" in _settings(WECOM_KF_ROLE_MAP='{"wkA":"onboarding"}').wecom_kf_roles_error
    duplicated = _settings(WECOM_KF_ROLE_MAP='{"wkA":"onboarding","wkB":"onboarding"}')
    assert "重复" in duplicated.wecom_kf_roles_error
    unknown = _settings(WECOM_KF_ROLE_MAP='{"wkA":"boss","wkB":"service"}')
    assert "未知角色" in unknown.wecom_kf_roles_error
    assert "未配置" in _settings(WECOM_KF_ROLE_MAP="").wecom_kf_roles_error
    # 写了但不是合法 JSON：不回退旧字段，按配置错误处理
    broken = _settings(
        WECOM_KF_OPEN_KFID="wkA",
        WECOM_KF_OPEN_KFID_SERVICE="wkB",
        WECOM_KF_ROLE_MAP="{wkA:onboarding}",
    )
    assert "不是合法的 JSON" in broken.wecom_kf_roles_error


def test_legacy_kfid_fields_only_synthesize_roles_when_map_empty() -> None:
    legacy = _settings(WECOM_KF_OPEN_KFID="wkA", WECOM_KF_OPEN_KFID_SERVICE="wkB")
    assert legacy.wecom_kf_roles == {"wkA": "onboarding", "wkB": "service"}
    assert legacy.wecom_kf_roles_error == ""

    mapped = _settings(
        WECOM_KF_OPEN_KFID="wkA",
        WECOM_KF_OPEN_KFID_SERVICE="wkB",
        WECOM_KF_ROLE_MAP='{"wkC":"onboarding","wkD":"service"}',
    )
    assert mapped.wecom_kf_roles == {"wkC": "onboarding", "wkD": "service"}

    # 两个字段填成同一个 kfid：映射里会少一个角色，直接算配置错误
    same = _settings(WECOM_KF_OPEN_KFID="wkA", WECOM_KF_OPEN_KFID_SERVICE="wkA")
    assert "缺少角色" in same.wecom_kf_roles_error


def test_history_is_appended_after_prompt_in_order(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """System Prompt 与最近历史是分开传的两个参数：prompt 在前、历史正序、本轮问题在 user_prompt。"""
    from app.services.llm_client import SYSTEM_PROMPT_SERVICE

    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(
        client,
        kf_stub,
        [_text_item("kf-hist-1", "怎么交单"), _text_item("kf-hist-2", "那接下来呢")],
    )

    assert len(model.calls) == 2
    system_prompt, user_prompt, history = model.calls[1]
    # 第一轮就把入驻账号换成了业务人设，第二轮沿用（粘性）
    assert system_prompt == SYSTEM_PROMPT_SERVICE
    assert history == [
        ("user", "怎么交单"),
        ("assistant", f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}"),
    ]
    # 本轮问题只出现在 user_prompt 里，历史不会被重复拼进 prompt
    assert "用户问题：那接下来呢" in user_prompt
    assert "怎么交单" not in user_prompt


# ---------------------------------------------------------------- 转人工的出口菜单
def test_send_menu_payload_matches_msgmenu_contract() -> None:
    """菜单消息构造：msgtype=msgmenu + click 项 id/文案，id 就是点击回传的 menu_id。"""
    import httpx

    from app.services.wecom_kf_client import WeComKfClient

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/gettoken":
            return httpx.Response(
                200, json={"errcode": 0, "access_token": "tok", "expires_in": 7200}
            )
        captured["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "msgid": "mid-1"})

    kf = WeComKfClient("corp", "secret", transport=httpx.MockTransport(handler))
    msgid = kf.send_menu(EXTERNAL, OPEN_KFID, "头", wecom_kf_flow.MENU_ITEMS, "尾")

    assert msgid == "mid-1"
    payload = captured["payload"]
    assert payload["touser"] == EXTERNAL and payload["open_kfid"] == OPEN_KFID
    assert payload["msgtype"] == "msgmenu"
    menu = payload["msgmenu"]
    assert menu["head_content"] == "头" and menu["tail_content"] == "尾"
    assert menu["list"] == [
        {"type": "click", "click": {"id": "cancel_handoff", "content": "取消转人工"}},
    ]


def test_handoff_sends_prompt_and_cancel_menu_then_defers_transfer(
    client, kf_settings, kf_stub
) -> None:
    """顺序必须是 回复 → 转人工提示 → 菜单 →（宽限后）trans；先 trans 就发不出菜单了（95018）。"""
    _post_event(client, kf_stub, [_text_item("kf-menu-1", "怎么交单")])

    assert kf_stub.events == ["text", "text", "menu"]
    assert len(kf_stub.menus) == 1
    external_userid, open_kfid, head, items, tail = kf_stub.menus[0]
    assert (external_userid, open_kfid) == (EXTERNAL, OPEN_KFID)
    # 菜单只有一个选项：取消转人工
    assert "不想等人工" in head
    assert tail == ""
    assert [item_id for item_id, _ in items] == ["cancel_handoff"]
    assert [content for _, content in items] == ["取消转人工"]
    # 提示里的秒数按配置值写死（60），不做"假装跳秒"的倒计时
    prompt = kf_stub.sent[1][2]
    assert "60 秒" in prompt and "随时取消" in prompt
    assert ai_guard.check_output(prompt, {"60"}).ok

    session = get_session_factory()()
    try:
        stats = wecom_kf_flow.promote_pending_handoffs(
            session, kf_stub, now=wecom_kf_flow.now_cn() + timedelta(seconds=61)
        )
        assert stats == {"promoted": 1, "skipped": 0, "failed": 0}
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.status == "handoff"
    finally:
        session.close()
    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]


def test_handoff_prompt_renders_configured_grace_seconds(
    client, kf_settings, kf_stub, monkeypatch
) -> None:
    """提示里的秒数必须来自配置，不是代码里另写一个常量。"""
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_KF_HANDOFF_GRACE_SECONDS", "30")
    get_settings.cache_clear()

    _post_event(client, kf_stub, [_text_item("kf-menu-13", "怎么交单")])

    prompt = kf_stub.sent[-1][2]
    assert "30 秒" in prompt
    assert ai_guard.check_output(prompt, {"30"}).ok


def test_non_text_handoff_also_sends_prompt_and_menu(client, kf_settings, kf_stub) -> None:
    _post_event(client, kf_stub, [_image_item("kf-menu-9")])
    assert kf_stub.events == ["text", "text", "menu"]


def test_menu_send_failure_does_not_block_handoff(client, kf_settings, kf_stub) -> None:
    kf_stub.fail_menu = True
    _post_event(client, kf_stub, [_text_item("kf-menu-8", "怎么交单")])

    session = get_session_factory()()
    try:
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.status == wecom_kf_flow.HANDOFF_PENDING
        row = session.get(wecom_models.WeComKfInbound, "kf-menu-8")
        assert row is not None and row.status == "done"
        wecom_kf_flow.promote_pending_handoffs(
            session, kf_stub, now=wecom_kf_flow.now_cn() + timedelta(seconds=61)
        )
    finally:
        session.close()
    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]


def test_menu_cancel_handoff_during_grace_stays_with_ai(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """宽限期内点「取消转人工」：不 trans、回一句确认、本地回到 AI；下一句仍由 AI 回答。"""
    session, conv_id, _ = _seed_pending(10)
    session.close()
    kf_stub.state = 1

    _post_event(client, kf_stub, [_menu_click_item("kf-menu-11", "cancel_handoff", "取消转人工")])

    assert kf_stub.trans == []
    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, wecom_kf_flow.CANCEL_HANDOFF_REPLY)]
    # 确认话术必须过既有输出校验：无数字、无链接、无服务承诺
    assert ai_guard.check_output(wecom_kf_flow.CANCEL_HANDOFF_REPLY, set()).ok
    check = get_session_factory()()
    try:
        conv = check.get(Conversation, conv_id)
        assert conv is not None and conv.status == "open" and conv.handoff_at is None
        # 保留转人工之前的上下文
        assert conv.context_reset_at is None
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-11")
        assert row is not None and row.status == "done"
        assert row.error == "menu:cancel_handoff:ok"
        # 取消之后不会再被后台扫描转进人工队列
        stats = wecom_kf_flow.promote_pending_handoffs(
            check, kf_stub, now=wecom_kf_flow.now_cn() + timedelta(seconds=61)
        )
        assert stats == {"promoted": 0, "skipped": 0, "failed": 0}
    finally:
        check.close()

    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)
    _post_event(client, kf_stub, [_text_item("kf-menu-3", "那审核要多久")])
    assert (EXTERNAL, OPEN_KFID, INNER_TEXT_ANSWER) in kf_stub.sent
    assert kf_stub.trans == []


def test_question_during_grace_cancels_handoff_and_ai_answers(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """宽限期内客户直接问别的：视为取消转接，AI 正常作答，不进人工队列。"""
    session, conv_id, _ = _seed_pending(10)
    session.close()
    kf_stub.state = 1
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(client, kf_stub, [_text_item("kf-menu-14", "怎么交单")])

    assert kf_stub.trans == []
    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}")]
    check = get_session_factory()()
    try:
        conv = check.get(Conversation, conv_id)
        assert conv is not None and conv.status == "open" and conv.handoff_at is None
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-14")
        assert row is not None and row.status == "done"
        stats = wecom_kf_flow.promote_pending_handoffs(
            check, kf_stub, now=wecom_kf_flow.now_cn() + timedelta(seconds=61)
        )
        assert stats == {"promoted": 0, "skipped": 0, "failed": 0}
    finally:
        check.close()


def test_explicit_human_request_during_grace_transfers_immediately(
    client, kf_settings, kf_stub
) -> None:
    """宽限期内客户明确要人工（「等人工」）：立即 trans，不等宽限到期。"""
    session, conv_id, now = _seed_pending(10)
    session.close()
    kf_stub.state = 1

    _post_event(client, kf_stub, [_text_item("kf-menu-12", "我等人工吧")])

    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]
    assert kf_stub.sent == []
    check = get_session_factory()()
    try:
        conv = check.get(Conversation, conv_id)
        assert conv is not None and conv.status == wecom_kf_flow.HANDOFF_WAIT
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-12")
        assert row is not None and row.status == "done" and row.error == "handoff_now"
        # 明确要人工：过了短阈值也不抢回（按长阈值算）
        stats = wecom_kf_flow.reclaim_idle_handoffs(
            check, kf_stub, now=now + timedelta(seconds=1000)
        )
        assert stats["reclaimed"] == 0
        assert check.get(Conversation, conv_id).status == wecom_kf_flow.HANDOFF_WAIT
    finally:
        check.close()


def test_menu_cancel_handoff_after_transfer_ends_human_session(
    client, kf_settings, kf_stub
) -> None:
    """已经进了人工队列（state=3）才点取消：发不出消息，沿用旧路径结束人工会话交还 AI。"""
    session, conv_id, _ = _seed_handoff([(60, 3)])
    session.close()
    kf_stub.state = 3

    _post_event(client, kf_stub, [_menu_click_item("kf-menu-2", "cancel_handoff", "取消转人工")])

    # 人工会话刚结束时 send_msg 必然 95018，所以这里不回话，只做状态机
    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 4, "")]
    assert kf_stub.sent == []
    check = get_session_factory()()
    try:
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-2")
        assert row is not None and row.status == "done"
        assert row.error == "menu:cancel_handoff:human"
        conv = check.get(Conversation, conv_id)
        assert conv is not None and conv.status == "open" and conv.handoff_at is None
        assert conv.context_reset_at is None
    finally:
        check.close()


def test_menu_cancel_handoff_after_grace_is_not_honored(client, kf_settings, kf_stub) -> None:
    """宽限已过期才点取消：限时已过，按到期逻辑入队，不再按取消处理。"""
    session, conv_id, _ = _seed_pending(90)
    session.close()
    kf_stub.state = 1

    _post_event(client, kf_stub, [_menu_click_item("kf-menu-16", "cancel_handoff", "取消转人工")])

    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]
    assert kf_stub.sent == []
    check = get_session_factory()()
    try:
        conv = check.get(Conversation, conv_id)
        assert conv is not None and conv.status == "handoff"
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-16")
        assert row is not None and row.status == "done"
        assert row.error == "menu:cancel_handoff_expired"
    finally:
        check.close()


def test_pending_handoff_promoted_after_grace(client, kf_settings, kf_stub) -> None:
    """宽限到期仍未选：自动 trans 进人工队列；未到期不转。"""
    session, conv_id, now = _seed_pending(10)
    try:
        assert wecom_kf_flow.promote_pending_handoffs(session, kf_stub, now=now) == {
            "promoted": 0,
            "skipped": 0,
            "failed": 0,
        }
        assert kf_stub.trans == []
        stats = wecom_kf_flow.promote_pending_handoffs(
            session, kf_stub, now=now + timedelta(seconds=61)
        )
        assert stats == {"promoted": 1, "skipped": 0, "failed": 0}
        conv = session.get(Conversation, conv_id)
        assert conv is not None and conv.status == "handoff"
    finally:
        session.close()
    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]


def test_kf_rejects_h5_only_handoff_wording(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """模型若照搬 h5 的答疑框/页面表单指路，kf 渠道整段换成 kf 兜底话术。"""
    model = StubModel(answer="在答疑框点「转人工」，或在页面表单留下手机号。")
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    _post_event(client, kf_stub, [_text_item("kf-msg-30", "怎么交单")])

    reply = kf_stub.sent[0][2]
    for term in ("答疑框", "页面表单", "点转人工"):
        assert term not in reply
    assert "已经帮你登记，会有同事联系你" in reply
    assert "身份证号、银行卡号或验证码" in reply

    session = get_session_factory()()
    try:
        trace = session.query(AiTrace).order_by(AiTrace.created_at.desc()).first()
        assert trace is not None and trace.guard_stage == "output_invalid"
        assert str(trace.blocked_reason).startswith("channel_mismatch:")
    finally:
        session.close()


def test_unknown_menu_id_is_ignored(client, kf_settings, kf_stub) -> None:
    session, conv_id, _ = _seed_handoff([(60, 3)])
    session.close()
    kf_stub.state = 3

    _post_event(client, kf_stub, [_menu_click_item("kf-menu-6", "other_item", "其他")])

    assert kf_stub.trans == []
    check = get_session_factory()()
    try:
        row = check.get(wecom_models.WeComKfInbound, "kf-menu-6")
        assert row is not None and row.status == "skipped"
        assert check.get(Conversation, conv_id).status == "handoff"
    finally:
        check.close()


def test_servicer_transfer_falls_back_to_queue(client, kf_settings, kf_stub, monkeypatch) -> None:
    """指定接待人不是该客服账号的接待人员（95014）时，要回落待接入池，否则转人工等于没转。"""
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_KF_HANDOFF_SERVICER", "SunKai")
    # 这个用例验的是 trans 的回落链路，关掉宽限直接转
    monkeypatch.setenv("WECOM_KF_HANDOFF_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    kf_stub.trans_error = 95014

    _post_event(client, kf_stub, [_text_item("kf-menu-7", "怎么交单")])

    assert kf_stub.trans == [
        (EXTERNAL, OPEN_KFID, 3, "SunKai"),
        (EXTERNAL, OPEN_KFID, 2, ""),
    ]


# ---------------------------------------------------------------- 会话状态守卫
def test_enter_session_event_sends_greeting(client, kf_settings, kf_stub) -> None:
    """事件 origin=4，但 enter_session 必须能发欢迎语：事件判断要在 origin 之前。"""
    resp = _post_event(client, kf_stub, [_enter_session_item("kf-ev-1")])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-ev-1")
        assert row is not None and row.status == "done"
        # 客户标识从 event 子对象里取，否则建不出会话
        assert row.open_kfid == OPEN_KFID and row.external_userid == EXTERNAL
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None
    finally:
        session.close()

    assert len(kf_stub.sent) == 1
    assert kf_stub.trans == []


def test_event_without_ids_does_not_create_conversation(client, kf_settings, kf_stub) -> None:
    resp = _post_event(client, kf_stub, [_enter_session_item("kf-ev-2", with_ids=False)])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-ev-2")
        assert row is not None and row.status == "skipped"
        assert row.error == "missing_ids"
        assert session.query(Conversation).count() == 0
    finally:
        session.close()

    assert kf_stub.sent == []


# ---------------------------------------------------------------- 欢迎语按 open_kfid 分流
def test_service_kfid_enter_session_sends_member_welcome(
    client, kf_settings, kf_stub, live_llm
) -> None:
    """「金卢比网络客服」的进入欢迎语面向合作会员：查使用指南/订单结算进度。"""
    from app.services.ai_chat import WELCOME_SERVICE_LIVE

    _post_event(
        client, kf_stub, [_enter_session_item("kf-ev-svc-1", open_kfid=OPEN_KFID_SERVICE)]
    )

    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID_SERVICE, WELCOME_SERVICE_LIVE)]
    assert WELCOME_SERVICE_LIVE.startswith("尊贵的金卢比会员")
    assert "使用指南" in WELCOME_SERVICE_LIVE and "结算进度" in WELCOME_SERVICE_LIVE

    # 欢迎语要落进会话审计，同时它也是"已招呼过"的去重依据
    session = get_session_factory()()
    try:
        conv = session.get(
            Conversation, wecom_kf_flow.conversation_id(OPEN_KFID_SERVICE, EXTERNAL)
        )
        assert conv is not None
        outbound = (
            session.query(Message)
            .filter(Message.conversation_id == conv.id, Message.direction == "outbound")
            .all()
        )
        assert [m.content for m in outbound] == [WELCOME_SERVICE_LIVE]
    finally:
        session.close()


def test_onboarding_kfid_enter_session_keeps_onboarding_welcome(
    client, kf_settings, kf_stub, live_llm
) -> None:
    from app.services.ai_chat import GREETING_LIVE

    _post_event(client, kf_stub, [_enter_session_item("kf-ev-onb-1")])

    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, GREETING_LIVE)]


def test_unknown_kfid_enter_session_is_rejected(
    client, kf_settings, kf_stub, live_llm
) -> None:
    """未登记账号的进入事件：不猜人设、不发欢迎语，标 failed 让运维看得见。"""
    _post_event(client, kf_stub, [_enter_session_item("kf-ev-unk-1", open_kfid=OPEN_KFID_UNKNOWN)])

    assert kf_stub.sent == []
    assert kf_stub.send_attempts == 0
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-ev-unk-1")
        assert row is not None and row.status == "failed" and row.error == "unknown_kfid"
    finally:
        session.close()


def test_demo_mode_uses_demo_welcome_for_each_account(client, kf_settings, kf_stub) -> None:
    """演示模式下两套欢迎语都要说明现状并转人工，不能假装 AI 可用。"""
    from app.services.ai_chat import GREETING_DEMO_KF, WELCOME_SERVICE_DEMO

    _post_event(client, kf_stub, [_enter_session_item("kf-ev-demo-1")])
    _post_event(
        client, kf_stub, [_enter_session_item("kf-ev-demo-2", open_kfid=OPEN_KFID_SERVICE)]
    )

    assert kf_stub.sent == [
        (EXTERNAL, OPEN_KFID, GREETING_DEMO_KF),
        (EXTERNAL, OPEN_KFID_SERVICE, WELCOME_SERVICE_DEMO),
    ]


@pytest.mark.parametrize("state", [2, 3, 4])
def test_enter_session_skipped_when_state_not_sendable(
    client, kf_settings, kf_stub, state
) -> None:
    """只有 0/1 允许 send_msg：排队/人工/已结束一律跳过，不重试、不猜状态。"""
    kf_stub.state = state
    msgid = f"kf-ev-state-{state}"

    _post_event(client, kf_stub, [_enter_session_item(msgid)])

    assert kf_stub.sent == []
    assert kf_stub.send_attempts == 0
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, msgid)
        assert row is not None and row.status == "skipped"
        assert row.error == f"service_state={state}"
    finally:
        session.close()


def test_enter_session_skipped_when_state_query_fails(client, kf_settings, kf_stub) -> None:
    kf_stub.state_error = "service_state/get errcode=95016"

    _post_event(client, kf_stub, [_enter_session_item("kf-ev-state-err")])

    assert kf_stub.sent == []
    assert kf_stub.send_attempts == 0
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-ev-state-err")
        assert row is not None and row.status == "skipped"
        assert row.error == f"service_state={wecom_kf_flow.SERVICE_STATE_UNKNOWN}"
    finally:
        session.close()


def test_duplicate_enter_session_does_not_resend_welcome(
    client, kf_settings, kf_stub, live_llm
) -> None:
    """同一会话短时间内重复进入：只招呼一次，第二条事件记账后跳过。"""
    _post_event(
        client,
        kf_stub,
        [_enter_session_item("kf-ev-dup-1"), _enter_session_item("kf-ev-dup-2")],
    )

    assert len(kf_stub.sent) == 1
    session = get_session_factory()()
    try:
        rows = {
            row.msgid: row
            for row in session.query(wecom_models.WeComKfInbound)
            .filter(wecom_models.WeComKfInbound.msgid.in_(("kf-ev-dup-1", "kf-ev-dup-2")))
            .all()
        }
        assert rows["kf-ev-dup-1"].status == "done"
        assert rows["kf-ev-dup-2"].status == "skipped"
        assert rows["kf-ev-dup-2"].error == "welcome_duplicate"
    finally:
        session.close()


def test_welcome_resends_after_dedupe_window(client, kf_settings, kf_stub, live_llm) -> None:
    """超过去重窗口后再进入：可以再招呼一次（不是永久只发一条）。"""
    _post_event(client, kf_stub, [_enter_session_item("kf-ev-win-1")])
    assert len(kf_stub.sent) == 1

    session = get_session_factory()()
    try:
        conv_id = wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL)
        for message in session.query(Message).filter(Message.conversation_id == conv_id).all():
            message.occurred_at = message.occurred_at - timedelta(seconds=601)
        session.commit()
    finally:
        session.close()

    _post_event(client, kf_stub, [_enter_session_item("kf-ev-win-2")])
    assert len(kf_stub.sent) == 2


def test_all_welcome_texts_pass_output_and_channel_guard(kf_settings) -> None:
    """配置里的每条欢迎语都必须过输出校验与渠道校验：改坏了在这里暴露，不靠线上静默丢弃。"""
    from app.services.ai_chat import KF_WELCOME_TEXTS, kf_welcome

    for persona, texts in KF_WELCOME_TEXTS.items():
        for mode, text in texts.items():
            output = ai_guard.check_output(text, set())
            assert output.ok, f"{persona}/{mode}: {output.reason}"
            assert ai_guard.check_channel_output(text, ai_guard.CHANNEL_WECOM_KF).ok

    assert kf_welcome(OPEN_KFID_SERVICE) == KF_WELCOME_TEXTS["service"]["live"]
    assert kf_welcome(OPEN_KFID_SERVICE, demo=True) == KF_WELCOME_TEXTS["service"]["demo"]
    assert kf_welcome(OPEN_KFID) == KF_WELCOME_TEXTS["onboarding"]["live"]
    # 未登记账号/空 kfid 没有欢迎语：由流程层拒绝，绝不回落成入驻咨询
    assert kf_welcome(OPEN_KFID_UNKNOWN) == ""
    assert kf_welcome("") == ""


def test_invalid_welcome_text_is_marked_failed_instead_of_silently_sent(
    client, kf_settings, kf_stub, monkeypatch
) -> None:
    """文案校验不过就不发（发出去就是对外承诺），但要标 failed 让告警看得见。"""
    monkeypatch.setattr(
        wecom_kf_flow, "kf_welcome", lambda open_kfid="", **_kw: "加我微信领资料：https://x.example"
    )

    _post_event(client, kf_stub, [_enter_session_item("kf-ev-bad-1")])

    assert kf_stub.sent == []
    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-ev-bad-1")
        assert row is not None and row.status == "failed"
        assert row.error.startswith("welcome_invalid:")
    finally:
        session.close()


def test_handoff_keyword_sends_single_merged_text(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """「转人工」命中：只发一条倒计时提示（不再先发固定应答），后面跟取消菜单。"""
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    resp = _post_event(client, kf_stub, [_text_item("kf-msg-20", "我要转人工")])
    assert resp.status_code == 200

    # 一条文本 + 一条菜单：客户不会连续收到两句意思相同的话
    assert kf_stub.events == ["text", "menu"]
    assert len(kf_stub.sent) == 1
    reply = kf_stub.sent[0][2]
    assert reply == wecom_kf_flow.handoff_prompt(60)
    assert "60 秒内可以随时取消" in reply
    # 固定应答那一套（"已经帮你登记，会有同事联系你"）不再出现
    assert "已经帮你登记" not in reply
    assert ai_guard.handoff_ack(ai_guard.CHANNEL_WECOM_KF) not in reply
    # kf 渠道指路：不出现 h5 的答疑框/页面表单/点转人工，且带安全提示
    for term in ("答疑框", "页面表单", "点转人工"):
        assert term not in reply
    assert "身份证号、银行卡号或验证码" in reply
    # 红线不变：提示仍过输出校验，数字白名单只放行配置的秒数
    assert ai_guard.check_output(reply, {"60"}).ok
    assert not ai_guard.check_output(reply, set()).ok

    session = get_session_factory()()
    try:
        tasks = session.query(HumanTask).all()
        assert len(tasks) == 1 and tasks[0].status == "pending"
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.status == wecom_kf_flow.HANDOFF_PENDING
        # 审计记录与客户所见一致：outbound 里存的是真正下发的倒计时文案
        outbound = (
            session.query(Message)
            .filter(Message.direction == "outbound")
            .order_by(Message.created_at.desc())
            .first()
        )
        assert outbound is not None and outbound.content == reply
        trace = session.query(AiTrace).order_by(AiTrace.created_at.desc()).first()
        assert trace is not None and trace.handoff is True
        assert str(trace.blocked_reason).startswith("handoff_keyword:")
        wecom_kf_flow.promote_pending_handoffs(
            session, kf_stub, now=wecom_kf_flow.now_cn() + timedelta(seconds=61)
        )
    finally:
        session.close()

    # 未配置接待人 → 宽限到期后转待接入池（state=2）
    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 2, "")]


def test_service_state_human_records_but_never_replies(client, kf_settings, kf_stub) -> None:
    # 官方 94669：3 = 由人工接待（send_msg 会被拒）
    kf_stub.state = 3
    resp = _post_event(client, kf_stub, [_text_item("kf-msg-10", "怎么交单")])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-msg-10")
        assert row is not None and row.status == "skipped"
        assert row.error == "service_state=3"
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.status == "handoff"
        assert [m.direction for m in session.query(Message).all()] == ["inbound"]
        # 人工接待中不重复落人工任务
        assert session.query(HumanTask).count() == 0
    finally:
        session.close()

    assert kf_stub.sent == []
    assert kf_stub.trans == []
    assert kf_stub.state_calls == [(EXTERNAL, OPEN_KFID)]


def test_service_state_queued_writes_human_task_without_sending(
    client, kf_settings, kf_stub
) -> None:
    # 官方 94669：2 = 待接入池排队中（send_msg 会被拒）
    kf_stub.state = 2
    resp = _post_event(client, kf_stub, [_text_item("kf-msg-11", "人工客服在吗")])
    assert resp.status_code == 200

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-msg-11")
        assert row is not None and row.status == "skipped"
        assert row.error == "service_state=2"
        tasks = session.query(HumanTask).all()
        assert len(tasks) == 1 and tasks[0].reason == "service_state_queued"
        assert tasks[0].status == "pending"
        conv = session.get(Conversation, wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL))
        assert conv is not None and conv.status == "handoff"
    finally:
        session.close()

    assert kf_stub.sent == []
    # 已经在待接入池里，不需要再 trans 一次
    assert kf_stub.trans == []


def test_service_state_untreated_replies_normally(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)

    resp = _post_event(client, kf_stub, [_text_item("kf-msg-12", "怎么交单")])
    assert resp.status_code == 200
    assert kf_stub.state_calls == [(EXTERNAL, OPEN_KFID)]
    # 「怎么交单」是业务话题：入驻账号换业务人设作答，回复前带一句过渡话术
    assert kf_stub.sent == [
        (EXTERNAL, OPEN_KFID, f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}")
    ]


def test_service_state_assistant_also_replies(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    # 官方 94677：1 = 由智能助手接待，同样允许 send_msg（这是会话的常态）
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)
    kf_stub.state = 1

    resp = _post_event(client, kf_stub, [_text_item("kf-msg-15", "怎么交单")])
    assert resp.status_code == 200
    assert kf_stub.sent == [
        (EXTERNAL, OPEN_KFID, f"{TRANSITION_LEAD}{INNER_TEXT_ANSWER}")
    ]
    assert kf_stub.trans == []


def test_send_95018_in_untreated_state_is_skipped_without_retry(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)
    kf_stub.state = 0
    kf_stub.fail_send = True
    kf_stub.fail_send_errcode = 95018

    _post_event(client, kf_stub, [_text_item("kf-msg-13", "怎么交单")])

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-msg-13")
        assert row is not None and row.status == "skipped"
        assert row.error == "session_status_invalid"
    finally:
        session.close()

    # 95018 说明状态在我们查完之后变了：不猜目标状态、不重复发送
    assert kf_stub.trans == []
    assert kf_stub.send_attempts == 1
    assert kf_stub.sent == []


def test_send_95018_with_unknown_state_is_skipped_without_retry(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    model = StubModel(answer=INNER_TEXT_ANSWER)
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: model)
    kf_stub.state_error = "service_state/get errcode=95016"
    kf_stub.fail_send = True
    kf_stub.fail_send_errcode = 95018

    _post_event(client, kf_stub, [_text_item("kf-msg-14", "怎么交单")])

    session = get_session_factory()()
    try:
        row = session.get(wecom_models.WeComKfInbound, "kf-msg-14")
        assert row is not None and row.status == "skipped"
        assert row.error == "session_status_invalid"
    finally:
        session.close()

    # 状态未知时不去猜"转智能助手"，只发一次并记账
    assert kf_stub.trans == []
    assert kf_stub.send_attempts == 1

def test_sync_msg_failure_returns_500_for_wecom_retry(client, kf_settings, kf_stub) -> None:
    class BrokenStub(StubKfClient):
        def sync_msg(self, cursor, token, open_kfid="", limit=1000):  # noqa: ANN001
            from app.services.wecom_kf_client import WeComKfError

            raise WeComKfError("sync_msg errcode=40001")

    from app.api.wecom import get_kf_client
    from app.main import app

    app.dependency_overrides[get_kf_client] = lambda: BrokenStub()
    try:
        params, body = _envelope(_event_xml())
        resp = client.post("/wecom/callback/kf", params=params, content=body)
        assert resp.status_code == 500
    finally:
        app.dependency_overrides.pop(get_kf_client, None)


# ---------------------------------------------------------------- 待入队宽限
def _seed_pending(age_seconds: int = 10):
    """建一条 handoff_pending 会话（已请求人工、还没 trans），返回 (session, conv_id, now)。"""
    from datetime import timedelta

    from app.core.clock import now_cn

    session = get_session_factory()()
    now = now_cn()
    conv_id = wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL)
    session.add(
        Conversation(
            id=conv_id,
            channel="wecom_kf",
            channel_user_id=EXTERNAL,
            campaign_id=f"kf:{OPEN_KFID}",
            status=wecom_kf_flow.HANDOFF_PENDING,
            client_ip_hash="h",
            handoff_at=now - timedelta(seconds=age_seconds),
            last_message_at=now - timedelta(seconds=age_seconds),
            created_at=now - timedelta(seconds=age_seconds),
        )
    )
    session.commit()
    return session, conv_id, now


# ---------------------------------------------------------------- 人工超时交还 AI
def _seed_handoff(idles: list[tuple[int, int]]):
    """建一条 handoff 会话 + 若干条入站记录（idle_seconds, origin），返回 (session, conv_id, now)。"""
    from datetime import timedelta

    from app.core.clock import now_cn

    session = get_session_factory()()
    now = now_cn()
    conv_id = wecom_kf_flow.conversation_id(OPEN_KFID, EXTERNAL)
    session.add(
        Conversation(
            id=conv_id,
            channel="wecom_kf",
            channel_user_id=EXTERNAL,
            campaign_id=f"kf:{OPEN_KFID}",
            status="handoff",
            client_ip_hash="h",
            handoff_at=now - timedelta(seconds=max(i for i, _ in idles)),
            last_message_at=now - timedelta(seconds=max(i for i, _ in idles)),
            created_at=now - timedelta(seconds=max(i for i, _ in idles)),
        )
    )
    for idx, (idle, origin) in enumerate(idles):
        session.add(
            wecom_models.WeComKfInbound(
                msgid=f"idle-{idx}-{idle}-{origin}",
                open_kfid=OPEN_KFID,
                external_userid=EXTERNAL,
                msgtype="text",
                origin=origin,
                content="x",
                status="skipped",
                conversation_id=conv_id,
                created_at=now - timedelta(seconds=idle),
            )
        )
    session.commit()
    return session, conv_id, now


def test_reclaim_over_threshold_ends_session_and_returns_to_ai(
    client, kf_settings, kf_stub
) -> None:
    session, conv_id, now = _seed_handoff([(7201, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats == {"reclaimed": 1, "skipped": 0, "failed": 0}
        # 3→1 不合法，唯一合法路径是 trans(4) 结束会话
        assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 4, "")]
        assert kf_stub.sent == []  # 不给客户发任何消息
        session.expire_all()
        conv = session.get(Conversation, conv_id)
        assert conv is not None and conv.status == "open" and conv.handoff_at is None
    finally:
        session.close()


def test_reclaim_long_threshold_boundary_is_not_reclaimed(client, kf_settings, kf_stub) -> None:
    # 人工已回过话 → 用长阈值；刚好等于 7200s（常见于整点扫描）不算超过
    session, conv_id, now = _seed_handoff([(7200, 3), (7200, 5)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert kf_stub.trans == []
        session.expire_all()
        assert session.get(Conversation, conv_id).status == "handoff"
    finally:
        session.close()


def test_unanswered_handoff_is_reclaimed_on_short_threshold(client, kf_settings, kf_stub) -> None:
    """转人工后接待人员一条都没回：15 分钟（默认 900s）就交还 AI。"""
    session, conv_id, now = _seed_handoff([(901, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats == {"reclaimed": 1, "skipped": 0, "failed": 0}
        assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 4, "")]
        session.expire_all()
        conv = session.get(Conversation, conv_id)
        assert conv is not None and conv.status == "open" and conv.handoff_at is None
    finally:
        session.close()


def test_unanswered_handoff_not_reclaimed_before_short_threshold(
    client, kf_settings, kf_stub
) -> None:
    session, _conv_id, now = _seed_handoff([(60, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert kf_stub.trans == []
    finally:
        session.close()


def test_answered_handoff_keeps_long_threshold(client, kf_settings, kf_stub) -> None:
    """接待人员回过话（origin=5）后，不能按短阈值 15 分钟抢回，只在长阈值后交还。"""
    session, conv_id, now = _seed_handoff([(901, 3), (600, 5)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert kf_stub.trans == []

        # 再往后（超过长阈值）就正常交还
        stats = wecom_kf_flow.reclaim_idle_handoffs(
            session, kf_stub, now=now + timedelta(seconds=7200)
        )
        assert stats["reclaimed"] == 1
        session.expire_all()
        assert session.get(Conversation, conv_id).status == "open"
    finally:
        session.close()


def test_unanswered_threshold_is_configurable(client, kf_settings, kf_stub, monkeypatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_KF_UNANSWERED_RECLAIM_SECONDS", "120")
    get_settings.cache_clear()
    session, conv_id, now = _seed_handoff([(121, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 1
        session.expire_all()
        assert session.get(Conversation, conv_id).status == "open"
    finally:
        session.close()
        get_settings.cache_clear()


def test_unanswered_threshold_change_keeps_session_when_larger(
    client, kf_settings, kf_stub, monkeypatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_KF_UNANSWERED_RECLAIM_SECONDS", "3600")
    get_settings.cache_clear()
    session, conv_id, now = _seed_handoff([(901, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert session.get(Conversation, conv_id).status == "handoff"
    finally:
        session.close()
        get_settings.cache_clear()


def test_reclaim_skipped_when_servicer_just_replied(client, kf_settings, kf_stub) -> None:
    # 客户 4 小时前发过，但接待人员 5 秒前刚回复（origin=5）→ 不能抢回
    session, conv_id, now = _seed_handoff([(14400, 3), (5, 5)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert kf_stub.trans == []
        session.expire_all()
        assert session.get(Conversation, conv_id).status == "handoff"
    finally:
        session.close()


def test_reclaim_skipped_when_customer_just_messaged(client, kf_settings, kf_stub) -> None:
    session, conv_id, now = _seed_handoff([(14400, 5), (30, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats["reclaimed"] == 0 and stats["skipped"] == 1
        assert kf_stub.trans == []
    finally:
        session.close()


def test_reclaim_disabled_when_threshold_is_zero(
    client, kf_settings, kf_stub, monkeypatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("WECOM_KF_AI_RECLAIM_SECONDS", "0")
    get_settings.cache_clear()
    session, _conv_id, now = _seed_handoff([(99999, 3)])
    try:
        stats = wecom_kf_flow.reclaim_idle_handoffs(session, kf_stub, now=now)
        assert stats == {"reclaimed": 0, "skipped": 0, "failed": 0}
        assert kf_stub.trans == []
    finally:
        session.close()
        get_settings.cache_clear()


# ---------------------------------------------------------------- 主动发送
def test_internal_send_requires_hmac(client, kf_settings, kf_stub) -> None:
    payload = {"externalUserId": EXTERNAL, "openKfId": OPEN_KFID, "text": "你好"}
    body = json.dumps(payload, ensure_ascii=False).encode()
    assert client.post("/internal/v1/kf/messages", content=body).status_code == 401

    headers = sign_internal("POST", "/internal/v1/kf/messages", body=body)
    resp = client.post("/internal/v1/kf/messages", content=body, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["data"]["msgId"] == "out_1"
    assert kf_stub.sent == [(EXTERNAL, OPEN_KFID, "你好")]


def test_internal_send_rejects_empty_text(client, kf_settings, kf_stub) -> None:
    body = json.dumps({"externalUserId": EXTERNAL, "text": "  "}).encode()
    headers = sign_internal("POST", "/internal/v1/kf/messages", body=body)
    resp = client.post("/internal/v1/kf/messages", content=body, headers=headers)
    assert resp.status_code == 400
    assert resp.json()["code"] == 6006


# ---------------------------------------------------------------- 结束会话 / 新会话
def test_close_keyword_ends_session_even_in_handoff(client, kf_settings, kf_stub) -> None:
    """人工接管中（本地 handoff）客户发「结束咨询」也要能结束并清上下文。"""
    from app.services import ai_guard

    session, conv_id, _ = _seed_handoff([(30, 3)])
    session.close()

    resp = _post_event(client, kf_stub, [_text_item("kf-close-1", "结束咨询")])
    assert resp.status_code == 200

    assert kf_stub.trans == [(EXTERNAL, OPEN_KFID, 4, "")]
    assert ai_guard.CLOSE_REPLY in [content for _, _, content in kf_stub.sent]

    check = get_session_factory()()
    try:
        row = check.get(wecom_models.WeComKfInbound, "kf-close-1")
        assert row is not None and row.status == "done" and row.error.startswith("closed:")
        conv = check.get(Conversation, conv_id)
        assert conv.status == "open" and conv.handoff_at is None
        assert conv.context_reset_at is not None
    finally:
        check.close()


def test_ended_service_state_starts_new_conversation(
    client, kf_settings, kf_stub, monkeypatch, live_llm
) -> None:
    """企微侧 state=4（人工在工作台点了结束）时，下一条消息必须开新会话、不带旧历史。"""

    session, conv_id, _ = _seed_handoff([(30, 3)])
    session.close()

    kf_stub.state = 4
    stub_model = StubModel(answer="那就先在用户端注册哈。")
    monkeypatch.setattr(wecom_kf_flow, "get_chat_model", lambda: stub_model)

    resp = _post_event(client, kf_stub, [_text_item("kf-new-1", "怎么注册")])
    assert resp.status_code == 200

    check = get_session_factory()()
    try:
        row = check.get(wecom_models.WeComKfInbound, "kf-new-1")
        assert row is not None and row.status == "done"
        new_id = row.conversation_id
        assert new_id != conv_id  # 换了会话 id
        new_conv = check.get(Conversation, new_id)
        assert new_conv is not None and new_conv.status == "open"
        # 新会话里只有本轮的消息，没有上一轮的内容
        contents = [
            m.content
            for m in check.query(Message).filter(Message.conversation_id == new_id).all()
        ]
        assert "x" not in contents
        # 送给模型的历史为空
        assert stub_model.calls and stub_model.calls[0][2] == []
    finally:
        check.close()
    assert len(kf_stub.sent) == 1  # 只发了一次回复，欢迎语不重复

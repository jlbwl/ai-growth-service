"""对话内身份验证 + 查本人佣金/结算。

覆盖验收要求的九类行为：未验证不查询、验证码错误、验证码过期、绑定幂等、
换号覆盖、渠道隔离、只能查本人、审计落库、发码限流。
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, List, Optional

from app.core.clock import now_cn
from app.db.models import IdentityBinding, IdentityBindingEvent, IdentityChallenge, Message
from app.services.promo_client import PromoError
from tests.conftest import StubModel

VISITOR = "visitor-web-0001"
PHONE_A = "13800004400"
PHONE_B = "13900005500"
USER_A = "u_4400"
USER_B = "u_5500"


def _summary(user_id: str, amount: float = 120.0) -> Dict[str, Any]:
    return {
        "userId": user_id,
        "stats": {
            "total": 5,
            "pending": 1,
            "approved": 1,
            "pendingPayment": 1,
            "settled": 2,
            "settledAmount": amount,
            "rejected": 0,
        },
        "recent": [
            {
                "id": "order_1",
                "productName": "测试商品A",
                "amount": 60.0,
                "status": "settled",
                "createdDate": "2026-12-15",
            }
        ],
        "generatedAt": "2026-12-17T10:00:00.000Z",
    }


class FakeIdentityPromo:
    def __init__(self) -> None:
        self.send_calls: List[Dict[str, Any]] = []
        self.verify_calls: List[Dict[str, Any]] = []
        self.summary_calls: List[Dict[str, Any]] = []
        self.correct_code = "123456"
        self.users = {PHONE_A: USER_A, PHONE_B: USER_B}
        self.summaries = {USER_A: _summary(USER_A), USER_B: _summary(USER_B, 88.0)}
        self.send_error: Optional[Exception] = None
        self.verify_error: Optional[Exception] = None
        self.summary_error: Optional[Exception] = None

    def send_sms_code(
        self, phone: str, scene: str, request_id: str, source_ip: str = ""
    ) -> Dict[str, Any]:
        self.send_calls.append(
            {"phone": phone, "scene": scene, "request_id": request_id, "source_ip": source_ip}
        )
        if self.send_error is not None:
            raise self.send_error
        return {"expiresIn": 300, "resendAfterSeconds": 60}

    def verify_sms_code(self, phone: str, code: str, scene: str) -> Dict[str, Any]:
        self.verify_calls.append({"phone": phone, "code": code, "scene": scene})
        if self.verify_error is not None:
            raise self.verify_error
        if code != self.correct_code:
            raise PromoError("验证码错误或已过期", 400, 2005)
        user_id = self.users.get(phone)
        if user_id is None:
            return {"verified": True, "phoneHash": "a" * 64, "registered": False, "userId": None}
        return {"verified": True, "phoneHash": "a" * 64, "registered": True, "userId": user_id}

    def fetch_commission_summary(
        self,
        promo_user_id: str,
        limit: int = 3,
        channel: str = "",
        channel_user_id: str = "",
    ) -> Dict[str, Any]:
        self.summary_calls.append(
            {
                "promo_user_id": promo_user_id,
                "limit": limit,
                "channel": channel,
                "channel_user_id": channel_user_id,
            }
        )
        if self.summary_error is not None:
            raise self.summary_error
        return self.summaries[promo_user_id]


def _use_fake(monkeypatch, fake: FakeIdentityPromo) -> None:
    from app.services import identity_verify

    monkeypatch.setattr(identity_verify, "_promo_factory", lambda: fake)


def _post(client, message: str, conversation_id: str = "", visitor: str = VISITOR):
    return client.post(
        "/api/chat/messages",
        json={
            "message": message,
            "conversationId": conversation_id,
            "campaignId": "test-idv",
            "visitorId": visitor,
        },
    )


def _start(client, visitor: str = VISITOR) -> str:
    data = _post(client, "我的佣金是多少", visitor=visitor).json()["data"]
    return str(data["conversationId"])


def _verify(
    client, phone: str = PHONE_A, visitor: str = VISITOR
) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    conv_id = _start(client, visitor)
    sent = _post(client, phone, conversation_id=conv_id, visitor=visitor).json()["data"]
    verified = _post(client, "123456", conversation_id=conv_id, visitor=visitor).json()["data"]
    return sent, verified, conv_id


def _fast_resend(monkeypatch) -> None:
    """跳过"两次发码最小间隔"：模拟用户已等到 60 秒之后。"""
    from app.core.config import get_settings

    monkeypatch.setenv("IDENTITY_RESEND_SECONDS", "0")
    get_settings.cache_clear()


def _allow_many_questions(monkeypatch) -> None:
    from app.core.config import get_settings
    from app.services.ai_chat import reset_limiter

    monkeypatch.setenv("AI_RL_CONV_PER_MIN", "100")
    get_settings.cache_clear()
    reset_limiter()


# ---------------------------------------------------------------- 未验证不查询
def test_unverified_query_only_prompts_and_never_queries(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)

    data = _post(client, "我的佣金是多少").json()["data"]

    assert data["handoff"] is False
    assert "验证" in data["reply"] and "手机号" in data["reply"]
    assert fake.summary_calls == []
    assert fake.send_calls == []
    assert db_session.query(IdentityBinding).count() == 0
    challenge = db_session.query(IdentityChallenge).one()
    assert challenge.status == "awaiting_phone"
    assert challenge.phone_message_id is None


def test_policy_question_still_goes_through_input_block(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)

    data = _post(client, "佣金比例是多少").json()["data"]

    assert "收入与费用口径" in data["reply"]  # ai_guard 的 commission 固定话术
    assert fake.send_calls == [] and fake.verify_calls == [] and fake.summary_calls == []
    assert db_session.query(IdentityChallenge).count() == 0


# ---------------------------------------------------------------- 完整链路
def test_full_flow_binds_and_answers_own_data(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)

    conv_id = _start(client)
    sent = _post(client, PHONE_A, conversation_id=conv_id).json()["data"]
    verified = _post(client, "123456", conversation_id=conv_id).json()["data"]

    assert "尾号 4400" in sent["reply"]
    assert len(fake.send_calls) == 1
    assert fake.send_calls[0]["scene"] == "identity_verify"
    assert fake.send_calls[0]["source_ip"].startswith("web:")
    assert "累计佣金（已发放）：120.00 元" in verified["reply"]
    assert "测试商品A" in verified["reply"]
    assert "我的-结算" in verified["reply"]

    binding = db_session.query(IdentityBinding).one()
    assert binding.channel == "web"
    assert binding.channel_user_id == VISITOR
    assert binding.promo_user_id == USER_A
    assert binding.status == "active"
    assert binding.phone_tail == "4400"

    assert fake.summary_calls[0]["promo_user_id"] == USER_A
    assert fake.summary_calls[0]["channel"] == "web"
    assert fake.summary_calls[0]["limit"] == 3
    # 号码原文在验证成功后立刻清空
    assert (
        db_session.query(Message).filter(Message.phone_e164.isnot(None)).count() == 0
    )
    # 验证码原文不落库
    contents = [row.content for row in db_session.query(Message).all()]
    assert "123456" not in contents
    assert "【验证码已隐藏】" in contents

    event = db_session.query(IdentityBindingEvent).one()
    assert event.action == "bind"
    assert event.new_promo_user_id == USER_A
    assert event.phone_tail == "4400"
    assert event.channel_user_id == VISITOR


def test_binding_persists_across_conversations_for_same_visitor(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _verify(client)

    again = _post(client, "我的佣金", conversation_id="").json()["data"]

    assert "120.00" in again["reply"]
    assert len(fake.verify_calls) == 1  # 没有重新验证
    assert len(fake.summary_calls) == 2
    assert again["handoff"] is False


# ---------------------------------------------------------------- 验证码错误 / 过期
def test_wrong_code_keeps_unverified_then_allows_retry(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    conv_id = _start(client)
    _post(client, PHONE_A, conversation_id=conv_id)

    wrong = _post(client, "000000", conversation_id=conv_id).json()["data"]
    assert "验证码不对或已经过期" in wrong["reply"]
    assert db_session.query(IdentityBinding).count() == 0
    challenge = db_session.query(IdentityChallenge).one()
    assert challenge.status == "awaiting_code"
    assert challenge.attempts == 1
    # 号码保留用于重试
    assert db_session.query(Message).filter(Message.phone_e164 == PHONE_A).count() == 1

    ok = _post(client, "123456", conversation_id=conv_id).json()["data"]
    assert "累计佣金（已发放）：120.00 元" in ok["reply"]
    assert db_session.query(IdentityBinding).count() == 1
    assert db_session.query(Message).filter(Message.phone_e164.isnot(None)).count() == 0


def test_expired_challenge_requires_restart(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    conv_id = _start(client)
    _post(client, PHONE_A, conversation_id=conv_id)

    challenge = db_session.query(IdentityChallenge).one()
    challenge.expires_at = now_cn() - timedelta(seconds=1)
    db_session.commit()

    data = _post(client, "123456", conversation_id=conv_id).json()["data"]
    assert "超时" in data["reply"]
    assert fake.verify_calls == []
    assert db_session.query(IdentityBinding).count() == 0
    db_session.expire_all()
    assert db_session.query(IdentityChallenge).one().status == "expired"
    assert db_session.query(Message).filter(Message.phone_e164.isnot(None)).count() == 0


def test_too_many_wrong_codes_abandons_challenge(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _allow_many_questions(monkeypatch)
    conv_id = _start(client)
    _post(client, PHONE_A, conversation_id=conv_id)

    replies = [
        _post(client, "000000", conversation_id=conv_id).json()["data"]["reply"]
        for _ in range(5)
    ]

    assert "错误次数太多" in replies[-1]
    assert len(fake.verify_calls) == 5
    assert db_session.query(IdentityBinding).count() == 0
    challenge = db_session.query(IdentityChallenge).one()
    assert challenge.status == "superseded"
    assert db_session.query(Message).filter(Message.phone_e164.isnot(None)).count() == 0

    # 再次查询必须重新发起验证，且绝不查数据
    again = _post(client, "我的佣金", conversation_id=conv_id).json()["data"]
    assert "验证" in again["reply"]
    assert fake.summary_calls == []


def test_unregistered_phone_gets_clear_message(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    conv_id = _start(client)
    _post(client, "13700000000", conversation_id=conv_id)

    data = _post(client, "123456", conversation_id=conv_id).json()["data"]

    assert "还没有注册账号" in data["reply"]
    assert db_session.query(IdentityBinding).count() == 0
    assert fake.summary_calls == []
    assert db_session.query(Message).filter(Message.phone_e164.isnot(None)).count() == 0


# ---------------------------------------------------------------- 幂等 / 换号 / 解绑
def test_reverify_same_account_is_idempotent(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _fast_resend(monkeypatch)
    _verify(client)
    binding_before = db_session.query(IdentityBinding).one()

    # 在同一个 visitor 的新会话里重新验证同一号码
    _post(client, "重新验证", conversation_id="")
    db_session.expire_all()
    challenge = (
        db_session.query(IdentityChallenge)
        .filter(IdentityChallenge.status == "awaiting_phone")
        .order_by(IdentityChallenge.created_at.desc())
        .first()
    )
    assert challenge is not None
    conv = challenge.conversation_id
    _post(client, PHONE_A, conversation_id=conv)
    _post(client, "123456", conversation_id=conv)

    assert db_session.query(IdentityBinding).count() == 1
    binding = db_session.query(IdentityBinding).one()
    assert binding.id == binding_before.id
    assert binding.promo_user_id == USER_A
    actions = [row.action for row in db_session.query(IdentityBindingEvent).all()]
    assert actions == ["bind", "verify"]
    assert len(fake.summary_calls) == 2


def test_reverify_with_new_phone_overwrites_and_audits(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _fast_resend(monkeypatch)
    _verify(client)

    _post(client, "重新验证", conversation_id="")
    db_session.expire_all()
    challenge = (
        db_session.query(IdentityChallenge)
        .filter(IdentityChallenge.status == "awaiting_phone")
        .order_by(IdentityChallenge.created_at.desc())
        .first()
    )
    assert challenge is not None
    conv = challenge.conversation_id
    _post(client, PHONE_B, conversation_id=conv)
    data = _post(client, "123456", conversation_id=conv).json()["data"]

    binding = db_session.query(IdentityBinding).one()
    assert binding.promo_user_id == USER_B
    assert binding.phone_tail == "5500"
    events = db_session.query(IdentityBindingEvent).order_by(IdentityBindingEvent.created_at).all()
    assert [row.action for row in events] == ["bind", "rebind"]
    assert events[-1].old_promo_user_id == USER_A
    assert events[-1].new_promo_user_id == USER_B
    # 查询的是新绑定的账号
    assert fake.summary_calls[-1]["promo_user_id"] == USER_B
    assert "88.00" in data["reply"]


def test_unbind_then_query_requires_verification_again(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _sent, verified, conv_id = _verify(client)
    assert verified["reply"]

    data = _post(client, "解绑", conversation_id=conv_id).json()["data"]
    assert "解除身份绑定" in data["reply"]
    binding = db_session.query(IdentityBinding).one()
    assert binding.status == "unbound"
    assert binding.unbound_at is not None
    assert db_session.query(IdentityBindingEvent).filter_by(action="unbind").count() == 1

    before = len(fake.summary_calls)
    ask = _post(client, "我的佣金", conversation_id=conv_id).json()["data"]
    assert "验证" in ask["reply"]
    assert len(fake.summary_calls) == before


# ---------------------------------------------------------------- 渠道隔离 / 只能查本人
def test_channels_are_isolated_even_with_same_user_key(
    client, db_session, fake_promo, monkeypatch, kf_role_map
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)

    _verify(client, phone=PHONE_A, visitor="shared-user-01")

    from app.services.ai_chat import answer_question

    kf_conv = "conv_kf_identity_01"
    stub = StubModel(answer="不该被调用")
    answer_question(
        db_session,
        question="我的佣金",
        conversation_id=kf_conv,
        campaign_id="kf:wkTESTKFSERVICE02",
        model=stub,
        channel="wecom_kf",
        channel_user_id="shared-user-01",
        open_kfid="wkTESTKFSERVICE02",
    )
    answer_question(
        db_session,
        question=PHONE_B,
        conversation_id=kf_conv,
        campaign_id="kf:wkTESTKFSERVICE02",
        model=stub,
        channel="wecom_kf",
        channel_user_id="shared-user-01",
        open_kfid="wkTESTKFSERVICE02",
    )
    result = answer_question(
        db_session,
        question="123456",
        conversation_id=kf_conv,
        campaign_id="kf:wkTESTKFSERVICE02",
        model=stub,
        channel="wecom_kf",
        channel_user_id="shared-user-01",
        open_kfid="wkTESTKFSERVICE02",
    )

    assert "88.00" in result.reply
    assert stub.calls == []  # 身份验证链路不调模型
    bindings = db_session.query(IdentityBinding).all()
    assert len(bindings) == 2
    by_channel = {row.channel: row for row in bindings}
    assert by_channel["web"].promo_user_id == USER_A
    assert by_channel["wecom_kf"].promo_user_id == USER_B
    assert fake.summary_calls[-1]["promo_user_id"] == USER_B
    assert fake.summary_calls[-1]["channel"] == "wecom_kf"


def test_channel_user_ids_are_case_sensitive(client, db_session, fake_promo, monkeypatch):
    """库默认 utf8mb4_unicode_ci 不区分大小写，绑定查找必须走大小写敏感的 key。"""
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _verify(client, phone=PHONE_A, visitor="Visitor-Case-01")

    data = _post(client, "我的佣金", conversation_id="", visitor="visitor-case-01").json()[
        "data"
    ]

    assert "验证" in data["reply"]
    assert len(fake.summary_calls) == 1
    assert db_session.query(IdentityBinding).count() == 1


def test_each_channel_user_only_queries_own_account(
    client, db_session, fake_promo, monkeypatch
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)

    _verify(client, phone=PHONE_A, visitor="visitor-00000001")
    _verify(client, phone=PHONE_B, visitor="visitor-00000002")

    assert [call["promo_user_id"] for call in fake.summary_calls] == [USER_A, USER_B]
    bindings = {
        row.channel_user_id: row.promo_user_id
        for row in db_session.query(IdentityBinding).all()
    }
    assert bindings == {"visitor-00000001": USER_A, "visitor-00000002": USER_B}


# ---------------------------------------------------------------- 审计 / 限流 / 异常
def test_audit_rows_never_contain_phone_or_code(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    _verify(client)

    rows = db_session.query(IdentityBindingEvent).all()
    dumped = " ".join(
        f"{row.action}{row.channel}{row.channel_user_id}{row.old_promo_user_id}"
        f"{row.new_promo_user_id}{row.phone_tail}{row.source}"
        for row in rows
    )
    assert PHONE_A not in dumped
    assert "123456" not in dumped


def test_send_rate_limit_blocks_fourth_send(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    from app.core.config import get_settings
    from app.services.ai_chat import reset_limiter
    from app.services.identity_verify import reset_limiter as reset_identity

    monkeypatch.setenv("IDENTITY_RESEND_SECONDS", "0")
    monkeypatch.setenv("IDENTITY_SENDS_PER_HOUR", "3")
    get_settings.cache_clear()
    reset_limiter()
    reset_identity()

    conv_id = _start(client)
    _post(client, PHONE_A, conversation_id=conv_id)
    _post(client, "重新发送", conversation_id=conv_id)
    _post(client, "重新发送", conversation_id=conv_id)
    data = _post(client, "重新发送", conversation_id=conv_id).json()["data"]

    assert "太频繁" in data["reply"]
    assert len(fake.send_calls) == 3


def test_points_and_phone_never_logged(
    client, db_session, fake_promo, monkeypatch, caplog
):
    fake = FakeIdentityPromo()
    _use_fake(monkeypatch, fake)
    caplog.set_level(logging.INFO)

    _verify(client)

    assert PHONE_A not in caplog.text
    assert "123456" not in caplog.text


def test_query_unavailable_keeps_binding(client, db_session, fake_promo, monkeypatch):
    fake = FakeIdentityPromo()
    fake.summary_error = PromoError("promo down", 500)
    _use_fake(monkeypatch, fake)

    _, verified, conv_id = _verify(client)
    assert "暂时查不到" in verified["reply"]
    assert db_session.query(IdentityBinding).one().status == "active"

    fake.summary_error = None
    retry = _post(client, "我的佣金", conversation_id=conv_id).json()["data"]
    assert "120.00" in retry["reply"]

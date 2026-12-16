from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict

import pytest


class FakePromo:
    """替代真实 PromoClient：模拟 promo 侧算哈希并返回契约形状。

    growth 已不再本地算哈希，所以哈希必须由"promo"回传——这里要验证的是
    "本地存的是 promo 返回的值"，而不是"增长侧算法对不对"。
    """

    def __init__(self) -> None:
        self.calls: list[Dict[str, Any]] = []
        self.fail = False
        self.hash_by_phone: Dict[str, str] = {}

    def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        if self.fail:
            from app.services.promo_client import PromoError

            raise PromoError("promo down", status_code=503)
        phone = str(payload["phone"])
        digest = self.hash_by_phone.setdefault(phone, hashlib.sha256(phone.encode()).hexdigest())
        return {
            "leadId": payload["leadId"],
            "phoneHash": digest,
            "phoneTail": phone[-4:],
            "matchStatus": "unmatched",
            "leadStatus": "unverified",
            "isNewLead": True,
            "phoneEncStored": True,
        }

    def revoke_consent(self, phone_hash: str, reason: str, requested_at: str) -> Dict[str, Any]:
        return {"revoked": True}


@pytest.fixture()
def fake_promo():
    from app.api.leads import get_promo_client
    from app.main import app

    fake = FakePromo()
    app.dependency_overrides[get_promo_client] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_promo_client, None)


def test_get_form_renders(client, fake_promo) -> None:
    resp = client.get("/p/test-p1?ch=douyin")
    assert resp.status_code == 200
    assert "登记一个名额" in resp.text
    assert 'value="douyin"' in resp.text
    # 同意勾选框默认不勾、按钮默认禁用
    assert 'type="checkbox"' in resp.text
    assert "disabled" in resp.text


def test_submit_without_agree_is_rejected(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    resp = client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "requestId": "r1"})
    assert resp.status_code == 200
    assert "请先勾选同意" in resp.text
    assert db_session.query(Lead).count() == 0
    assert fake_promo.calls == []


def test_submit_with_agree_creates_lead_and_syncs(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    resp = client.post(
        "/p/test-p1",
        data={"phone": "13800138000", "ch": "douyin", "requestId": "r2", "agree": "1"},
    )
    assert resp.status_code == 200
    assert "提交成功" in resp.text

    leads = db_session.query(Lead).all()
    assert len(leads) == 1
    lead = leads[0]
    # 哈希与后四位都必须是 promo 回传的那份，本地不自己算
    assert lead.phone_hash == fake_promo.hash_by_phone["13800138000"]
    assert len(lead.phone_hash or "") == 64
    assert lead.phone_tail == "8000"
    assert lead.channel == "douyin"
    assert lead.campaign_id == "test-p1"
    assert lead.promo_sync_status == "synced"
    assert lead.match_status == "unmatched"

    assert len(fake_promo.calls) == 1
    payload = fake_promo.calls[0]
    assert payload["channel"] == "douyin"
    assert payload["campaignId"] == "test-p1"
    assert payload["consent"]["source"] == "h5_form"
    assert payload["consent"]["version"]


def test_variant_phone_gets_same_promo_hash(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "a"})
    client.post(
        "/p/test-p1",
        data={"phone": "+86 138-0013-8000", "ch": "douyin", "agree": "1", "requestId": "b"},
    )

    leads = db_session.query(Lead).all()
    assert len(leads) == 2
    # 两种写法规范化后是同一个号 → promo 返回同一个哈希 → 本地两行哈希一致
    assert leads[0].phone_hash == leads[1].phone_hash == fake_promo.hash_by_phone["13800138000"]
    # 第二次同号：不再算首触
    assert leads[0].is_first_touch is True
    assert leads[1].is_first_touch is False


def test_promo_failure_does_not_lose_lead(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    fake_promo.fail = True
    resp = client.post("/p/test-p1", data={"phone": "13900139000", "ch": "x", "agree": "1", "requestId": "c"})
    assert resp.status_code == 200
    assert "提交成功" in resp.text

    lead = db_session.query(Lead).one()
    assert lead.promo_sync_status == "failed"
    assert lead.promo_sync_error
    # 拿不到 promo 哈希时不编造：phone_hash 为 NULL，绝不退回本地算
    assert lead.phone_hash is None
    assert lead.phone_tail == ""


def test_invalid_phone_returns_form_error(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    resp = client.post("/p/test-p1", data={"phone": "138****8000", "ch": "douyin", "agree": "1"})
    assert resp.status_code == 200
    assert "手机号格式不正确" in resp.text
    assert db_session.query(Lead).count() == 0


def test_json_endpoint_requires_agree(client, fake_promo) -> None:
    resp = client.post("/api/leads", json={"phone": "13800138000", "ch": "douyin"})
    assert resp.status_code == 400
    assert resp.json()["code"] == 6006


def test_plain_phone_is_never_persisted(client, fake_promo, db_session) -> None:
    """明文手机号不得落库：任何列都不许出现，只允许哈希与后四位。"""
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "p"})

    lead = db_session.query(Lead).one()
    for column in Lead.__table__.columns:
        assert "13800138000" not in str(getattr(lead, column.name) or ""), column.name
    assert lead.phone_tail == "8000"


def test_plain_phone_is_never_logged(client, fake_promo, caplog) -> None:
    """明文手机号不得进日志（脱敏必须在写日志之前）。"""
    caplog.set_level(logging.INFO)

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "l"})

    assert fake_promo.calls, "没有真的走 promo，这条断言没有意义"
    # 先证明这条路径确实打了日志（否则"日志里没有手机号"是空断言）
    assert "[lead] 已落库" in caplog.text
    assert "13800138000" not in caplog.text
    assert "138****8000" not in caplog.text

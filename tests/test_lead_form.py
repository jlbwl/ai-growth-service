from __future__ import annotations

from typing import Any, Dict

import pytest


class FakePromo:
    """替代真实 PromoClient：记录调用并返回契约形状。"""

    def __init__(self) -> None:
        self.calls: list[Dict[str, Any]] = []
        self.fail = False

    def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        if self.fail:
            from app.services.promo_client import PromoError

            raise PromoError("promo down", status_code=503)
        return {
            "leadId": payload["leadId"],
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


def test_variant_phone_hits_same_hash(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "a"})
    client.post(
        "/p/test-p1",
        data={"phone": "+86 138-0013-8000", "ch": "douyin", "agree": "1", "requestId": "b"},
    )

    leads = db_session.query(Lead).all()
    assert len(leads) == 2
    assert leads[0].phone_hash == leads[1].phone_hash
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

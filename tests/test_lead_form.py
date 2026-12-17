from __future__ import annotations

import logging
from datetime import UTC
from typing import Any, Dict

import pytest

from tests.conftest import _real_client, _start_stub, _use_client


def test_get_form_renders(client, fake_promo) -> None:
    resp = client.get("/p/test-p1?ch=douyin")
    assert resp.status_code == 200
    assert "登记一个名额" in resp.text
    assert 'value="douyin"' in resp.text
    # 同意勾选框默认不勾、按钮默认禁用
    assert 'type="checkbox"' in resp.text
    assert "disabled" in resp.text


def test_form_uses_external_scripts_only(client, fake_promo) -> None:
    """线上 CSP 是 script-src 'self'（无 unsafe-inline），内联脚本会被浏览器拦掉。

    曾因勾选同意后的启用逻辑写在模板内联 <script> 里，被 CSP 拦截后按钮永远是
    禁用态、点了没反应（手机号与勾选都正确也提交不了）。前端逻辑必须走静态文件。
    """
    body = client.get("/p/test-p1?ch=douyin").text
    assert "/static/lead_form.js" in body
    pos = body.find("<script")
    while pos != -1:
        tag_end = body.find(">", pos)
        assert "src=" in body[pos:tag_end], f"出现内联脚本：{body[pos:tag_end]}"
        pos = body.find("<script", tag_end)


def test_lead_form_js_syncs_button_with_consent(client) -> None:
    resp = client.get("/static/lead_form.js")
    assert resp.status_code == 200
    assert "btn.disabled = !agree.checked" in resp.text
    assert "addEventListener('change'" in resp.text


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
    """两种写法 + 不同 requestId，但 promo 同号只保留一行，本地也必须只有一行。"""
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "a"})
    client.post(
        "/p/test-p1",
        data={"phone": "+86 138-0013-8000", "ch": "douyin", "agree": "1", "requestId": "b"},
    )

    leads = db_session.query(Lead).all()
    assert len(leads) == 1
    assert leads[0].phone_hash == fake_promo.hash_by_phone["13800138000"]
    # leadId 以 promo 为准：第二次提交复用了 promo 回传的首条 leadId
    assert leads[0].id == fake_promo.lead_id_by_key[("13800138000", "douyin", "test-p1")]
    assert leads[0].is_first_touch is True


def test_business_key_wins_even_if_promo_returns_new_id(client, fake_promo, db_session) -> None:
    """promo 回传抖动（同号同渠道同活动却给了新 leadId）时，本地仍只保留首次那行。"""
    from app.db.models import Lead

    fake_promo.reuse_lead_id = False
    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "a"})
    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "b"})

    leads = db_session.query(Lead).all()
    assert len(leads) == 1
    assert leads[0].id == fake_promo.calls[0]["leadId"]
    assert leads[0].is_first_touch is True


def test_same_phone_two_channels_keeps_two_rows(client, fake_promo, db_session) -> None:
    """同号跨渠道必须各留一行：否则"哪个渠道带来的人多"永远算不清。"""
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "c1"})
    client.post(
        "/p/test-p1",
        data={"phone": "13800138000", "ch": "xiaohongshu", "agree": "1", "requestId": "c2"},
    )

    leads = db_session.query(Lead).order_by(Lead.created_at).all()
    assert len(leads) == 2
    assert [x.channel for x in leads] == ["douyin", "xiaohongshu"]
    # 两条 id 分别等于 promo 两次回传的 id，且互不相同
    assert [x.id for x in leads] == [c["leadId"] for c in fake_promo.calls]
    assert leads[0].id != leads[1].id
    assert leads[0].is_first_touch is True
    assert leads[1].is_first_touch is False


def test_same_phone_two_campaigns_keeps_two_rows(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    client.post("/p/a1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "k1"})
    client.post("/p/a2", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "k2"})

    leads = db_session.query(Lead).all()
    assert len(leads) == 2
    assert {x.campaign_id for x in leads} == {"a1", "a2"}


def test_different_phones_two_rows(client, fake_promo, db_session) -> None:
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "p1"})
    client.post("/p/test-p1", data={"phone": "13900139000", "ch": "douyin", "agree": "1", "requestId": "p2"})

    leads = db_session.query(Lead).all()
    assert len(leads) == 2
    assert {x.phone_tail for x in leads} == {"8000", "9000"}


def test_same_request_id_is_idempotent(client, fake_promo, db_session) -> None:
    """同一 requestId 重发：本地 1 行，且第二次不再打 promo。"""
    from app.db.models import Lead

    data = {"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "idem-1"}
    assert client.post("/p/test-p1", data=data).status_code == 200
    assert client.post("/p/test-p1", data=data).status_code == 200

    leads = db_session.query(Lead).all()
    assert len(leads) == 1
    assert leads[0].request_id == "idem-1"
    assert leads[0].id == fake_promo.lead_id_by_key[("13800138000", "douyin", "test-p1")]
    assert len(fake_promo.calls) == 1, "第二次提交不应再调用 promo"


def test_persisted_times_are_cn_not_utc(client, fake_promo, db_session) -> None:
    """落库时间必须是东八区：与 now_cn() 差 <60s，且明显不是 UTC（差约 8 小时）。"""
    from datetime import datetime

    from app.core.clock import now_cn
    from app.db.models import Lead

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "t1"})
    lead = db_session.query(Lead).one()

    assert abs((lead.created_at - now_cn()).total_seconds()) < 60
    assert abs((lead.consent_at - now_cn()).total_seconds()) < 60
    assert lead.promo_synced_at is not None
    assert abs((lead.promo_synced_at - now_cn()).total_seconds()) < 60

    utc_now = datetime.now(UTC).replace(tzinfo=None)
    assert abs((lead.created_at - utc_now).total_seconds()) > 7 * 3600, "落库时间仍是 UTC"


def test_promo_payload_times_carry_cn_offset(client, fake_promo) -> None:
    """发给 promo 的时间必须带 +08:00：拼成 Z 会让 promo 再 +8 小时（实测快 8 小时）。"""
    from datetime import datetime, timedelta

    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "o1"})
    payload = fake_promo.calls[0]

    for value in (payload["consent"]["acceptedAt"], payload["occurredAt"]):
        assert value.endswith("+08:00"), value
        parsed = datetime.fromisoformat(value)
        assert parsed.utcoffset() == timedelta(hours=8)
        # 换算成 UTC 后应与真实当前时刻接近（不是把东八区墙钟当 UTC）
        utc = parsed.astimezone(tz=None).replace(tzinfo=None)
        assert abs((datetime.now() - utc).total_seconds()) < 120


def test_json_endpoint_uses_campaign_id_not_cp(client, fake_promo, db_session) -> None:
    """campaignId 只认 campaignId 字段，cp 参数已废弃。"""
    from app.db.models import Lead

    resp = client.post(
        "/api/leads",
        json={"phone": "13800138000", "ch": "douyin", "agree": True, "campaignId": "c-1", "cp": "legacy"},
    )
    assert resp.status_code == 200
    assert db_session.query(Lead).one().campaign_id == "c-1"


@pytest.mark.parametrize("path", ["/p/test-p1", "/api/leads"])
def test_promo_timeout_fails_fast_without_persisting(client, db_session, path) -> None:
    """promo 超时：不落半条线索，统一 503 + 系统繁忙。"""
    base_url, server = _start_stub(status=200, delay=1.0)
    try:
        with _use_client(_real_client(base_url, timeout_ms=150)):
            if path == "/api/leads":
                resp = client.post(
                    path, json={"phone": "13800138000", "ch": "douyin", "agree": True}
                )
                assert resp.json()["code"] == 6504
            else:
                resp = client.post(
                    path, data={"phone": "13800138000", "ch": "douyin", "agree": "1"}
                )
                assert "系统繁忙，请稍后重试" in resp.text
            assert resp.status_code == 503
    finally:
        server.shutdown()
        server.server_close()
    _assert_nothing_persisted(db_session)


def test_promo_500_fails_fast_without_persisting(client, db_session) -> None:
    """promo 500：不落库，503 + 系统繁忙（不把上游状态码抛给用户）。"""
    base_url, server = _start_stub(status=500, delay=0)
    try:
        with _use_client(_real_client(base_url)):
            resp = client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1"})
            assert resp.status_code == 503
            assert "系统繁忙，请稍后重试" in resp.text
            assert "500" not in resp.text
    finally:
        server.shutdown()
        server.server_close()
    _assert_nothing_persisted(db_session)


def test_promo_connection_refused_fails_fast_without_persisting(client, db_session) -> None:
    """promo 连不上（端口无人监听）：不落库，503 + 系统繁忙。"""
    with _use_client(_real_client("http://127.0.0.1:1", timeout_ms=200)):
        resp = client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1"})
        assert resp.status_code == 503
        assert "系统繁忙，请稍后重试" in resp.text
    _assert_nothing_persisted(db_session)


def test_promo_business_rejection_is_shown_to_user(client, db_session) -> None:
    """promo 明确拒绝（4xx 业务码）时回显它的原因，仍不落库。"""
    from app.services.promo_client import PromoError

    class RejectingPromo:
        def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
            raise PromoError("手机号不可用（masked）", status_code=400, code=2004)

    with _use_client(RejectingPromo()):
        resp = client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1"})
        assert resp.status_code == 400
        assert "手机号不可用" in resp.text
    _assert_nothing_persisted(db_session)


def _assert_nothing_persisted(db_session: Any) -> None:
    from app.db.models import Lead

    assert db_session.query(Lead).count() == 0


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


def test_plain_phone_is_never_logged_on_failure(client, caplog) -> None:
    """失败路径同样不许把明文写进日志。"""
    from app.services.promo_client import PromoError

    class TimeoutPromo:
        def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
            raise PromoError("请求 promo 失败：ReadTimeout", retryable=True)

    caplog.set_level(logging.INFO)
    with _use_client(TimeoutPromo()):
        client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1"})

    assert "[lead] promo 调用失败" in caplog.text
    assert "13800138000" not in caplog.text


def test_template_response_uses_new_positional_signature(client, fake_promo, monkeypatch) -> None:
    """防回归：Starlette 1.x 只认 (request, name, context)。

    旧写法 TemplateResponse("lead_form.html", {...}) 在 1.x 下会把 context 当成模板名，
    运行期报 TypeError: unhashable type: 'dict'（线上曾整页 500，且本地 0.46 测不出来）。
    """
    from starlette.requests import Request

    import app.api.leads as leads_api

    captured: Dict[str, Any] = {}
    real = leads_api.templates.TemplateResponse

    def spy(*args: Any, **kwargs: Any) -> Any:
        captured["args"] = args
        return real(*args, **kwargs)

    monkeypatch.setattr(leads_api.templates, "TemplateResponse", spy)
    assert client.get("/p/test-p1?ch=douyin").status_code == 200

    args = captured["args"]
    assert not isinstance(args[0], str), "第一个参数必须是 Request，不能是模板名字符串"
    assert isinstance(args[0], Request)
    assert args[1] == "lead_form.html"
    assert isinstance(args[2], dict)
    assert args[2]["campaign_id"] == "test-p1"

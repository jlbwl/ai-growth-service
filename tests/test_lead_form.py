from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
from datetime import UTC
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Generator, Tuple

import pytest


class FakePromo:
    """替代真实 PromoClient：模拟 promo 侧算哈希、并模拟同号唯一键行为。

    growth 不再本地算哈希，哈希必须由"promo"回传——验证的是
    "本地存的是 promo 返回的值"，而不是"增长侧算法对不对"。

    reuse_lead_id=True 模拟线上真实行为：promo 的
    uniq_lead_source_phone_channel_campaign 让同号只保留一行，
    再次提交会回传那一行原有的 leadId（isNewLead=False）。
    """

    def __init__(self) -> None:
        self.calls: list[Dict[str, Any]] = []
        self.hash_by_phone: Dict[str, str] = {}
        self.lead_id_by_phone: Dict[str, str] = {}
        self.reuse_lead_id = True

    def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        phone = str(payload["phone"])
        digest = self.hash_by_phone.setdefault(phone, hashlib.sha256(phone.encode()).hexdigest())
        known = self.lead_id_by_phone.get(phone)
        if known and self.reuse_lead_id:
            promo_lead_id, is_new = known, False
        else:
            promo_lead_id, is_new = str(payload["leadId"]), True
            self.lead_id_by_phone[phone] = promo_lead_id
        return {
            "leadId": promo_lead_id,
            "phoneHash": digest,
            "phoneTail": phone[-4:],
            "matchStatus": "unmatched",
            "leadStatus": "unverified",
            "isNewLead": is_new,
            "phoneEncStored": True,
        }

    def revoke_consent(self, phone_hash: str, reason: str, requested_at: str) -> Dict[str, Any]:
        return {"revoked": True}


class _PromoStub(BaseHTTPRequestHandler):
    """最小 promo 桩：可控状态码与响应延迟（用来造 500 与超时）。"""

    status = 500
    delay = 0.0

    def do_POST(self) -> None:  # noqa: N802  BaseHTTPRequestHandler 的约定命名
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if type(self).delay:
            time.sleep(type(self).delay)
        body = json.dumps({"code": 6500, "message": "stub down", "data": None}).encode()
        try:
            self.send_response(type(self).status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已超时断开，桩继续活着不影响断言
            pass

    def log_message(self, *args: Any) -> None:
        pass


def _start_stub(status: int, delay: float) -> Tuple[str, HTTPServer]:
    stub = type("_Stub", (_PromoStub,), {"status": status, "delay": delay})
    server = HTTPServer(("127.0.0.1", 0), stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}", server


@pytest.fixture()
def fake_promo() -> Generator[FakePromo, None, None]:
    from app.api.leads import get_promo_client
    from app.main import app

    fake = FakePromo()
    app.dependency_overrides[get_promo_client] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_promo_client, None)


@contextlib.contextmanager
def _use_client(client_obj: Any) -> Generator[None, None, None]:
    """把真实 PromoClient 注入到路由（验证真实的错误分类路径，而不是假异常）。"""
    from app.api.leads import get_promo_client
    from app.main import app

    app.dependency_overrides[get_promo_client] = lambda: client_obj
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_promo_client, None)


def _real_client(base_url: str, timeout_ms: int = 300) -> Any:
    from app.services.promo_client import PromoClient

    # max_retries=0：快速失败场景下不必真的等退避，但错误分类逻辑完全一样
    return PromoClient(base_url=base_url, keys={"t-2026a": "secret-a"}, key_id="t-2026a",
                       timeout_ms=timeout_ms, max_retries=0)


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
    assert leads[0].id == fake_promo.lead_id_by_phone["13800138000"]
    assert leads[0].is_first_touch is True


def test_promo_returns_two_ids_keeps_two_rows(client, fake_promo, db_session) -> None:
    """若 promo 侧确实新建了两条（无同号唯一键），本地就以它回传的两个 leadId 各落一行。"""
    from app.db.models import Lead

    fake_promo.reuse_lead_id = False
    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "a"})
    client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "b"})

    leads = db_session.query(Lead).order_by(Lead.created_at).all()
    assert len(leads) == 2
    assert {x.id for x in leads} == {c["leadId"] for c in fake_promo.calls}
    assert leads[0].is_first_touch is True
    assert leads[1].is_first_touch is False


def test_same_request_id_is_idempotent(client, fake_promo, db_session) -> None:
    """同一 requestId 重发：本地 1 行，且第二次不再打 promo。"""
    from app.db.models import Lead

    data = {"phone": "13800138000", "ch": "douyin", "agree": "1", "requestId": "idem-1"}
    assert client.post("/p/test-p1", data=data).status_code == 200
    assert client.post("/p/test-p1", data=data).status_code == 200

    leads = db_session.query(Lead).all()
    assert len(leads) == 1
    assert leads[0].request_id == "idem-1"
    assert leads[0].id == fake_promo.lead_id_by_phone["13800138000"]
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

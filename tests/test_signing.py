from __future__ import annotations

import time
from typing import Any

import pytest

from app.core.signing import (
    EXP_PARAM,
    SIG_PARAM,
    STATUS_INVALID,
    STATUS_MISSING,
    STATUS_OFF,
    STATUS_VALID,
    UNKNOWN_CHANNEL,
    build_canonical,
    resolve_sign,
    sign_params,
    verify_params,
)

KEY = "test-signing-key-please-change"


class _FakeSettings:
    def __init__(self, key: str) -> None:
        self.lead_param_signing_key = key

CAMPAIGN = "test-e2e"
CHANNEL = "douyin"


# ---------- 纯函数层 ----------

def test_canonical_covers_both_channel_and_campaign() -> None:
    assert build_canonical(CAMPAIGN, CHANNEL) == f"v1|{CAMPAIGN}|{CHANNEL}|"
    # 大小写/空白不该改变归属
    assert build_canonical(" Test-E2E ", " DouYin ") == build_canonical(CAMPAIGN, CHANNEL)


def test_valid_signature_passes() -> None:
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    assert len(sig) == 32
    assert verify_params(KEY, CAMPAIGN, CHANNEL, "", sig) is True


def test_channel_tamper_fails() -> None:
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    assert verify_params(KEY, CAMPAIGN, "xiaohongshu", "", sig) is False


def test_campaign_tamper_fails() -> None:
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    assert verify_params(KEY, "test-other", CHANNEL, "", sig) is False


def test_missing_signature_fails() -> None:
    assert verify_params(KEY, CAMPAIGN, CHANNEL, "", "") is False
    assert verify_params("", CAMPAIGN, CHANNEL, "", sign_params(KEY, CAMPAIGN, CHANNEL)) is False


def test_expiry() -> None:
    expired = str(int(time.time()) - 10)
    sig_expired = sign_params(KEY, CAMPAIGN, CHANNEL, expired)
    assert verify_params(KEY, CAMPAIGN, CHANNEL, expired, sig_expired) is False

    future = str(int(time.time()) + 3600)
    sig_future = sign_params(KEY, CAMPAIGN, CHANNEL, future)
    assert verify_params(KEY, CAMPAIGN, CHANNEL, future, sig_future) is True
    # 换成另一个 exp 也过不了（exp 参与签名）
    assert verify_params(KEY, CAMPAIGN, CHANNEL, expired, sig_future) is False


def test_modes_outcome() -> None:
    good = sign_params(KEY, CAMPAIGN, CHANNEL)
    assert resolve_sign(KEY, "off", CAMPAIGN, CHANNEL, "", "") == (False, STATUS_OFF)
    assert resolve_sign(KEY, "warn", CAMPAIGN, CHANNEL, good, "") == (True, STATUS_VALID)
    assert resolve_sign(KEY, "warn", CAMPAIGN, CHANNEL, "", "") == (False, STATUS_MISSING)
    assert resolve_sign(KEY, "warn", CAMPAIGN, CHANNEL, "bad", "") == (False, STATUS_INVALID)
    # 未知 mode 回退到 warn，不抛错
    assert resolve_sign(KEY, "whatever", CAMPAIGN, CHANNEL, "", "") == (False, STATUS_MISSING)


def test_generate_and_verify_closed_loop(monkeypatch) -> None:
    """脚本生成的 URL 必须能被路由层校验通过。"""
    import scripts.sign_url as sign_url

    monkeypatch.setattr(sign_url, "get_settings", lambda: _FakeSettings(KEY))
    url = sign_url.build_url("https://www.jlbtg.cn/growth-api", CAMPAIGN, CHANNEL)

    assert url.startswith("https://www.jlbtg.cn/growth-api/p/test-e2e?")
    query = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
    assert query["ch"] == CHANNEL
    assert verify_params(KEY, CAMPAIGN, CHANNEL, query.get(EXP_PARAM, ""), query[SIG_PARAM]) is True
    # 默认不带过期参数
    assert EXP_PARAM not in query


# ---------- 路由层 ----------

@pytest.fixture()
def signing(monkeypatch):
    """把 signing key 与 mode 注入到全局 settings（路由通过 get_settings 读取）。"""
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "lead_param_signing_key", KEY, raising=False)
    monkeypatch.setattr(settings, "lead_param_sign_mode", "warn", raising=False)
    return settings


def _submit(client, *, ch: str, sig: str = "", exp: str = "", request_id: str = "sign-1",
            phone: str = "13800138000", campaign: str = CAMPAIGN) -> Any:
    return client.post(
        f"/p/{campaign}",
        data={"phone": phone, "ch": ch, "agree": "1", "requestId": request_id,
              "sig": sig, "exp": exp},
    )


def test_signed_submit_is_valid(client, fake_promo, db_session, signing) -> None:
    from app.db.models import Lead

    _submit(client, ch=CHANNEL, sig=sign_params(KEY, CAMPAIGN, CHANNEL))
    lead = db_session.query(Lead).one()
    assert lead.sign_status == STATUS_VALID
    assert lead.channel == CHANNEL


def test_tampered_channel_in_warn_mode_is_kept_but_marked(client, fake_promo, db_session, signing) -> None:
    """warn：线索照收，渠道仍是提交值，只打标记（灰度观察用）。"""
    from app.db.models import Lead

    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    resp = _submit(client, ch="xiaohongshu", sig=sig)
    assert resp.status_code == 200
    assert "提交成功" in resp.text

    lead = db_session.query(Lead).one()
    assert lead.sign_status == STATUS_INVALID
    assert lead.channel == "xiaohongshu"  # 未降级


def test_tampered_channel_in_enforce_mode_downgrades(client, fake_promo, db_session, signing) -> None:
    """enforce：验签失败 → 固定枚举 unknown，但线索不丢。"""
    from app.db.models import Lead

    signing.lead_param_sign_mode = "enforce"
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    resp = _submit(client, ch="xiaohongshu", sig=sig)
    assert resp.status_code == 200

    lead = db_session.query(Lead).one()
    assert lead.sign_status == STATUS_INVALID
    assert lead.channel == UNKNOWN_CHANNEL


def test_tampered_campaign_in_enforce_mode_downgrades(client, fake_promo, db_session, signing) -> None:
    from app.db.models import Lead

    signing.lead_param_sign_mode = "enforce"
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    resp = _submit(client, ch=CHANNEL, sig=sig, request_id="sign-cp")
    assert resp.status_code == 200
    # 路径换成另一个 campaign，签名就不再匹配；换手机号避免 promo 同号把两行并成一行
    resp2 = _submit(
        client, ch=CHANNEL, sig=sig, request_id="sign-cp2",
        phone="13900139001", campaign="other-campaign",
    )
    assert resp2.status_code == 200

    # 两次提交可能同秒落库，必须按 campaign 定位，不能依赖 created_at 顺序
    legit = db_session.query(Lead).filter(Lead.campaign_id == CAMPAIGN).one()
    tampered = db_session.query(Lead).filter(Lead.campaign_id == "other-campaign").one()
    assert legit.sign_status == STATUS_VALID
    assert legit.channel == CHANNEL
    assert tampered.sign_status == STATUS_INVALID
    assert tampered.channel == UNKNOWN_CHANNEL


def test_unsigned_legacy_link_still_works_in_warn(client, fake_promo, db_session, signing) -> None:
    from app.db.models import Lead

    resp = _submit(client, ch=CHANNEL)
    assert resp.status_code == 200
    assert "提交成功" in resp.text
    lead = db_session.query(Lead).one()
    assert lead.sign_status == STATUS_MISSING
    assert lead.channel == CHANNEL


def test_off_mode_skips_verification(client, fake_promo, db_session, signing) -> None:
    from app.db.models import Lead

    signing.lead_param_sign_mode = "off"
    resp = _submit(client, ch="xiaohongshu", sig="完全不对的签名")
    assert resp.status_code == 200
    lead = db_session.query(Lead).one()
    assert lead.sign_status == STATUS_OFF
    assert lead.channel == "xiaohongshu"


def test_get_form_carries_sig_into_hidden_fields(client, fake_promo, signing) -> None:
    sig = sign_params(KEY, CAMPAIGN, CHANNEL)
    resp = client.get(f"/p/{CAMPAIGN}?ch={CHANNEL}&sig={sig}")
    assert resp.status_code == 200
    assert f'name="sig" value="{sig}"' in resp.text

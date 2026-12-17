"""同意口径统一：留资页与聊天内留资必须使用同一版本、同一正文、同一哈希。"""

from __future__ import annotations

from app.core import consent


def test_form_and_chat_share_one_consent_version() -> None:
    from app.api import leads as leads_api
    from app.services import lead_capture

    assert leads_api.CONSENT_VERSION == consent.CONSENT_VERSION
    assert lead_capture.CONSENT_VERSION == consent.CONSENT_VERSION
    assert leads_api.CONSENT_TEXT_HASH == lead_capture.CONSENT_TEXT_HASH
    assert leads_api.CONSENT_TEXT == consent.CONSENT_TEXT


def test_chat_prompt_contains_full_consent_body() -> None:
    from app.services import lead_capture

    prompt = lead_capture.CONSENT_PROMPT.format(tail="4400")
    # 聊天提示必须覆盖全文关键要素：回访用途、撤回权、政策名
    assert consent.CONSENT_POLICY in prompt
    assert "未完成注册时可能通过电话或微信回访" in prompt
    assert "我可随时要求删除或撤回同意" in prompt
    assert "尾号 4400" in prompt

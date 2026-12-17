"""安全相关小工具：留资参数签名。"""

from __future__ import annotations

import hashlib
import hmac
from typing import Iterable, Optional


def sign_lead_params(key: str, channel: str, campaign_id: str) -> str:
    """对 ?ch= 做签名，防止渠道被改写（渠道错了整条 ROI 统计都错）。"""
    if not key:
        return ""
    payload = f"{channel}|{campaign_id}".encode()
    return hmac.new(key.encode("utf-8"), payload, hashlib.sha256).hexdigest()[:16]


def verify_lead_params(key: str, channel: str, campaign_id: str, signature: str) -> bool:
    expected = sign_lead_params(key, channel, campaign_id)
    if not expected or not signature:
        # 未配置签名 key 时不强制校验（本地开发），生产必须配置
        return not key
    return hmac.compare_digest(expected, signature)


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def first_present(values: Iterable[Optional[str]]) -> Optional[str]:
    for value in values:
        if value:
            return value
    return None

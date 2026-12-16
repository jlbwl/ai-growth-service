"""安全相关小工具：留资参数签名、企微回调签名校验。"""

from __future__ import annotations

import hashlib
import hmac
from typing import Iterable, List, Optional


def sign_lead_params(key: str, channel: str, campaign_id: str) -> str:
    """对 ?ch=&cp= 做签名，防止渠道被改写（渠道错了整条 ROI 统计都错）。"""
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


def verify_wecom_signature(token: str, timestamp: str, nonce: str, echostr: str) -> bool:
    """企微回调 URL 校验：sha1(sort(token, timestamp, nonce)) == echostr。

    这是"明文模式"的校验；AES 解密（安全模式）在取得 AES_KEY 后再补。
    """
    if not token:
        return False
    items: List[str] = sorted([token, timestamp, nonce])
    digest = hashlib.sha1("".join(items).encode("utf-8")).hexdigest()  # noqa: S324 企微规范固定 sha1
    return hmac.compare_digest(digest, echostr or "")


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def first_present(values: Iterable[Optional[str]]) -> Optional[str]:
    for value in values:
        if value:
            return value
    return None

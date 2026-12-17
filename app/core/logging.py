"""日志：统一入口 + 元数据脱敏。

与 promo 侧保持同一套口径（9 类），因为两边日志会进同一个采集系统：
手机号、回访密文（v1:）、64 位哈希、签名头、nonce、验证码、rawBody/body、
token/password/secret、IP。
脱敏必须发生在写日志之前——进了采集系统就收不回来。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

_SENSITIVE_EXACT = re.compile(
    r"^(code|smscode|sms_code|verifycode|verify_code|verificationcode|captcha|nonce|signature|rawbody|raw_body|body)$",
    re.IGNORECASE,
)
_SENSITIVE_CONTAINS = re.compile(
    r"(password|passwd|pwd|secret|token|authorization|cookie|api_?key)", re.IGNORECASE
)
_CN_MOBILE = re.compile(r"\b1[3-9]\d{9}\b")
_PII_CIPHER = re.compile(r"v1:[A-Za-z0-9+/=]{8,}")
_SHA256_HEX = re.compile(r"\b[a-f0-9]{64}\b", re.IGNORECASE)
_SIGNATURE_HEX = re.compile(r"\b[a-f0-9]{40,128}\b", re.IGNORECASE)
_IPV4 = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")

_MAX_STR = 512
_MAX_DEPTH = 6


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 7:
        return "***"
    return f"{digits[:3]}****{digits[-4:]}"


def redact_text(value: str) -> str:
    if len(value) > _MAX_STR:
        return f"<redacted {len(value)} chars>"
    out = _PII_CIPHER.sub("v1:***", value)
    out = _CN_MOBILE.sub(lambda m: mask_phone(m.group(0)), out)
    out = _SHA256_HEX.sub(lambda m: m.group(0)[:8] + "…", out)
    out = _SIGNATURE_HEX.sub(lambda m: m.group(0)[:8] + "…", out)
    return out


def redact_ip(value: str) -> str:
    return _IPV4.sub(lambda m: f"{m.group(1)}.{m.group(2)}.{m.group(3)}.***", value)


def _walk(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "<depth-limit>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return f"<bytes {len(value)}>"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (list, tuple)):
        return [_walk(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {k: _entry(str(k), v, depth + 1) for k, v in value.items()}
    return f"<{type(value).__name__}>"


def _entry(key: str, value: Any, depth: int = 0) -> Any:
    if isinstance(value, bytes):
        return f"<bytes {len(value)}>"
    if _SENSITIVE_EXACT.match(key):
        low = key.lower()
        if low in ("nonce", "signature") and isinstance(value, str):
            return value[:6] + "…"
        return "***"
    if _SENSITIVE_CONTAINS.search(key):
        return "***"
    if key.lower() == "ip" and isinstance(value, str):
        return redact_ip(value)
    if key.lower() == "phone" and isinstance(value, str):
        return mask_phone(value)
    if "phonehash" in key.lower() and isinstance(value, str):
        return value[:8] + "…"
    return _walk(value, depth)


def redact_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not meta:
        return meta
    return {k: _entry(k, v) for k, v in meta.items()}


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    )
    # httpx 默认在 INFO 打完整 URL，企微接口的 access_token 就在 query 里，
    # 会原样进日志采集系统；压到 WARNING，排查靠我们自己的 path/errcode 日志。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)

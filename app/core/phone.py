"""手机号规范化与哈希。

**必须与 promo 侧 `apps/api/src/internal/phone/normalize.ts` 逐条一致**：
任一侧改了规则而另一侧没改，就会出现"看起来都对、就是匹配不上"的隐性故障。
用例见《ai-growth-normalizePhone-用例.md》（28 条）。

8 步顺序（不可调换）：
1 空值判定 → 2 全角转半角 → 3 去零宽 → 4 去空白 → 5 去分隔符
→ 6 仅在长度严格匹配时剥离国家码 → 7 正则校验 → 8 产出 / 跳过原因
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Optional, Tuple, Union

_FULLWIDTH_OFFSET = 0xFEE0
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)
_SEPARATORS = str.maketrans({"-": None, "－": None, "(": None, ")": None, "（": None, "）": None,
                             ".": None, "·": None})
_MOBILE = re.compile(r"^1[3-9]\d{9}$")

CLEANABLE = "cleanable"
UNFIXABLE = "unfixable"


@dataclass(frozen=True)
class NormalizeResult:
    ok: bool
    value: str
    reason: str


def _to_halfwidth(text: str) -> str:
    out = []
    for ch in text:
        code = ord(ch)
        if 0xFF10 <= code <= 0xFF19 or code in (0xFF0B, 0xFF08, 0xFF09, 0xFF0D):
            out.append(chr(code - _FULLWIDTH_OFFSET))
        else:
            out.append(ch)
    return "".join(out)


def normalize_phone(raw: Union[str, None]) -> NormalizeResult:
    if raw is None:
        return NormalizeResult(False, "", "empty")
    text = str(raw)
    if not text.strip():
        return NormalizeResult(False, "", "empty")
    # 掩码号先判：清洗后仍带 *，哈希它会生成永不匹配的假哈希
    if "*" in text:
        return NormalizeResult(False, "", "masked")

    text = _to_halfwidth(text)
    text = text.translate(_ZERO_WIDTH)
    text = re.sub(r"\s+", "", text)
    text = text.translate(_SEPARATORS)

    for prefix in ("+86", "0086", "86"):
        if text.startswith(prefix):
            rest = text[len(prefix):]
            if _MOBILE.match(rest):
                text = rest
                break

    if _MOBILE.match(text):
        return NormalizeResult(True, text, "")

    if not text.isdigit():
        # 含字母 / 其他符号
        if text.startswith("+") or text.startswith("00"):
            return NormalizeResult(False, "", "non_cn")
        return NormalizeResult(False, "", "non_digit")
    if text.startswith("+"):
        return NormalizeResult(False, "", "non_cn")
    if len(text) != 11:
        return NormalizeResult(False, "", "length")
    return NormalizeResult(False, "", "not_mobile")


def phone_tail(normalized: str) -> str:
    return normalized[-4:]


def hash_phone(normalized: str, key_b64: str) -> str:
    """HMAC-SHA256(normalize(phone))，输出 64 位小写 hex。

    与 promo 的 `INTERNAL_PHONE_HASH_KEY` 必须是同一把 key、同一个 keyId，
    否则两侧哈希永不相等。
    """
    import base64

    key = base64.b64decode(key_b64)
    return hmac.new(key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def split_phone_hash(phone: str, key_b64: str) -> Tuple[Optional[str], str, str]:
    """返回 (hash 或 None, tail, reason)。"""
    result = normalize_phone(phone)
    if not result.ok:
        return None, "", result.reason
    return hash_phone(result.value, key_b64), phone_tail(result.value), ""

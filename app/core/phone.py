"""手机号规范化（**不计算哈希**）。

哈希只在 promo 侧用 `INTERNAL_PHONE_HASH_KEY` 计算并随 `internal/v1/leads` 响应回传，
本系统不持有那把 key、也不做本地哈希——本地算一份只会多一份泄漏面，且一旦两侧
key 不一致就会产生"看起来都对、就是匹配不上"的隐性故障。

规范化规则必须与 promo 侧 `apps/api/src/internal/phone/normalize.ts` 逐条一致：
本系统先本地过一遍，仅为在调 promo 之前拦下明显非法输入（省一次网络往返）；
最终落库用的哈希与后四位一律以 promo 返回值为准。
用例见《ai-growth-normalizePhone-用例.md》（28 条）。

8 步顺序（不可调换）：
1 空值判定 → 2 全角转半角 → 3 去零宽 → 4 去空白 → 5 去分隔符
→ 6 仅在长度严格匹配时剥离国家码 → 7 正则校验 → 8 产出 / 跳过原因
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Union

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

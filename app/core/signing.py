"""渠道参数防篡改（`ch` + `campaign_id` 一起签）。

为什么两者都签：`ch` 在 query、`campaign_id` 在路径，只签一个的话另一个可任意改，
而 ROI 统计是按「哪个渠道 × 哪个活动」算的，改任何一个都能把业绩挪走。

参数约定
--------
- `sig`：32 位小写 hex，**必填**才能算「已签名」
- `exp`：可选，Unix 秒（字符串）。**默认不带**——抖音/小红书的主页链接是长期固定的，
  强制短期过期会让所有历史物料在上线 7 天后集体失效。

签名串（`|` 分隔，v1 固定 4 段）

    v1|<campaign_id>|<ch>|<exp>

    sig = hex(HMAC-SHA256(LEAD_PARAM_SIGNING_KEY, 签名串))[:32]

`exp` 为空串表示不过期；`campaign_id` / `ch` 一律先做 trim + 小写归一，
避免 `Douyin` 与 `douyin` 算出两个签名（大小写不该改变归属）。

三态开关 `LEAD_PARAM_SIGN_MODE`
-------------------------------
- `off`     ：不验签，`sign_status=off`（等价于改造前的行为，用于回滚）
- `warn`    ：默认。验签失败仍按提交的 `ch` 落库，但 `sign_status=invalid|missing`
              并打告警日志——先观察有多少老链接/被改链接，再决定是否收紧
- `enforce` ：验签失败把渠道降级为 `UNKNOWN_CHANNEL`（固定枚举），**线索照收不丢**，
              只是不把不可信的渠道计入归因
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Optional

SIG_PARAM = "sig"
EXP_PARAM = "exp"

MODE_OFF = "off"
MODE_WARN = "warn"
MODE_ENFORCE = "enforce"
MODES = (MODE_OFF, MODE_WARN, MODE_ENFORCE)

# 验签失败时使用的固定渠道值：单独一个枚举，不和 other 混在一起，
# 否则「用户真从 other 来」与「渠道被改」在报表里无法区分。
UNKNOWN_CHANNEL = "unknown"

# 结果标识，写入 leads.sign_status
STATUS_OFF = "off"
STATUS_VALID = "valid"
STATUS_INVALID = "invalid"
STATUS_MISSING = "missing"

_VERSION = "v1"
_SIG_LEN = 32


def _norm(value: str) -> str:
    return (value or "").strip().lower()


def build_canonical(campaign_id: str, channel: str, exp: str = "") -> str:
    return "|".join([_VERSION, _norm(campaign_id), _norm(channel), (exp or "").strip()])


def sign_params(key: str, campaign_id: str, channel: str, exp: str = "") -> str:
    canonical = build_canonical(campaign_id, channel, exp)
    digest = hmac.new(key.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:_SIG_LEN]


def verify_params(key: str, campaign_id: str, channel: str, exp: Optional[str], sig: Optional[str]) -> bool:
    """签名与过期时间一起校验；密钥为空或签名缺失一律 False。"""
    if not key or not sig:
        return False
    expected = sign_params(key, campaign_id, channel, exp or "")
    if not hmac.compare_digest(expected, sig.strip().lower()):
        return False
    if exp:
        try:
            exp_ts = int(exp)
        except (TypeError, ValueError):
            return False
        if exp_ts and exp_ts < int(time.time()):
            return False
    return True


def resolve_sign(key: str, mode: str, campaign_id: str, channel: str,
                 sig: Optional[str], exp: Optional[str]) -> tuple[bool, str]:
    """返回 (是否可信, sign_status)。不抛异常——留资页不能因为签名问题 500。"""
    mode = (mode or MODE_WARN).strip().lower()
    if mode not in MODES:
        mode = MODE_WARN
    if mode == MODE_OFF:
        return False, STATUS_OFF
    if not sig:
        return False, STATUS_MISSING
    if verify_params(key, campaign_id, channel, exp, sig):
        return True, STATUS_VALID
    return False, STATUS_INVALID

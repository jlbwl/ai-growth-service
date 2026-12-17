"""个人信息处理同意的唯一口径（留资页与聊天内留资共用）。

背景：留资页用 `2026-12-16`、聊天内留资用 `2026-12-17`，两处措辞也不一致
（"填写" vs "提供"、聊天版缺"未完成注册时可能电话/微信回访"）。同意凭证的
`version` + `textHash` 是举证依据，两套口径会让同一份政策出现两个哈希，事后无法
说明用户当年到底同意了哪一版。这里收敛为一份版本 + 一段正文 + 一个哈希：

- `CONSENT_TEXT` 是留资页展示、也是哈希计算的**全文**；
- 聊天内提示用 `CONSENT_POLICY` + `CONSENT_BODY` 拼出同一段正文，语义与全文一致；
- 改文案必须同时改 `CONSENT_VERSION`，否则历史凭证的版本号会指向新文案。
"""

from __future__ import annotations

import hashlib

CONSENT_VERSION = "2026-12-17"
CONSENT_POLICY = "《个人信息处理规则》"
CONSENT_BODY = (
    "平台可使用我提供的手机号与我联系，并用于账号注册、业务办理与流程通知；"
    "未完成注册时可能通过电话或微信回访。我可随时要求删除或撤回同意。"
)
CONSENT_TEXT = f"我已阅读并同意{CONSENT_POLICY}，{CONSENT_BODY}"
CONSENT_TEXT_HASH = hashlib.sha256(CONSENT_TEXT.encode("utf-8")).hexdigest()

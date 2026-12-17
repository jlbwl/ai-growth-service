"""微信客服（kf）渠道适配器：只做"渠道语义 → 统一消息模型"的翻译。

真正的编排在 `app/services/wecom_kf_flow.py`（回调→拉取→落库→AI/转人工），
HTTP 细节在 `app/services/wecom_kf_client.py`。本类保留统一接口，便于后续
把 kf 与其它渠道放在同一层比较能力（`Capabilities`）。

注意 kf 的发送目标是 (open_kfid, external_userid) 二元组，而统一接口只给了
`conversation_id`；因此发送不在这里做（避免在适配器里反查库），
业务侧统一走 `api/wecom.py` 的内部发送接口或 `WeComKfClient.send_text`。
"""

from __future__ import annotations

from typing import Any, Dict, List

from app.channels.base import (
    Capabilities,
    ChannelAdapter,
    FeatureDisabled,
    InboundMessage,
    SendResult,
)
from app.core.clock import now_cn
from app.core.wecom_crypto import WeComCrypto, WeComCryptoError


class WeComKfAdapter(ChannelAdapter):
    channel = "wecom_kf"
    capabilities = Capabilities(
        can_read_external=True, can_add_friend=False, can_proactive=True, can_profile=True
    )

    def __init__(self, token: str = "", aes_key: str = "", corp_id: str = "") -> None:
        self._token = token
        self._aes_key = aes_key
        self._corp_id = corp_id

    def verify(self, payload: Dict[str, Any]) -> bool:
        """payload: msg_signature / timestamp / nonce / encrypt。"""
        if not (self._token and self._aes_key and self._corp_id):
            raise FeatureDisabled("WECOM_TOKEN / WECOM_AES_KEY / WECOM_CORP_ID 未配置")
        try:
            crypto = WeComCrypto(self._token, self._aes_key, self._corp_id)
        except WeComCryptoError as exc:
            raise FeatureDisabled(str(exc)) from None
        return crypto.verify(
            str(payload.get("msg_signature", "")),
            str(payload.get("timestamp", "")),
            str(payload.get("nonce", "")),
            str(payload.get("encrypt", "")),
        )

    def parse(self, payload: Dict[str, Any]) -> List[InboundMessage]:
        """把 sync_msg 的 msg_list 映射为统一入站消息（非文本以 [类型] 占位）。"""
        messages: List[InboundMessage] = []
        for item in payload.get("msg_list") or []:
            if not isinstance(item, dict):
                continue
            msgid = str(item.get("msgid") or "")
            if not msgid:
                continue
            msgtype = str(item.get("msgtype") or "")
            if msgtype == "text":
                content = str((item.get("text") or {}).get("content") or "")
            else:
                content = f"[{msgtype}]"
            messages.append(
                InboundMessage(
                    channel=self.channel,
                    provider_msg_id=msgid,
                    content=content,
                    occurred_at=now_cn(),
                    channel_user_id=str(item.get("external_userid") or ""),
                    campaign_id=f"kf:{item.get('open_kfid') or ''}",
                    raw=item,
                )
            )
        return messages

    def send(self, conversation_id: str, text: str) -> SendResult:
        raise FeatureDisabled(
            "kf 发送需要 (open_kfid, external_userid)，请走 /internal/v1/kf/messages 或 WeComKfClient"
        )

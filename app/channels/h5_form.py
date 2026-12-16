"""h5_form：MVP 唯一的真实渠道（零企微依赖）。

留资表单提交即一条"入站消息"，provider_msg_id 用前端请求幂等键，
这样重复点击提交不会产生两条消息。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List

from app.channels.base import Capabilities, ChannelAdapter, InboundMessage, SendResult
from app.core.security import constant_time_eq


class H5FormAdapter(ChannelAdapter):
    channel = "h5_form"
    capabilities = Capabilities()

    def __init__(self, form_token_key: str = "") -> None:
        self._key = form_token_key

    def verify(self, payload: Dict[str, Any]) -> bool:
        # 未配置签名 key 时（本地开发）不强制；生产必须配置
        if not self._key:
            return True
        return constant_time_eq(str(payload.get("formToken", "")), str(payload.get("expectedToken", "")))

    def parse(self, payload: Dict[str, Any]) -> List[InboundMessage]:
        return [
            InboundMessage(
                channel=self.channel,
                provider_msg_id=str(payload.get("requestId") or uuid.uuid4().hex),
                content=str(payload.get("message") or "表单留资"),
                occurred_at=datetime.utcnow(),
                channel_user_id="",
                campaign_id=str(payload.get("campaignId") or ""),
                raw={"campaignId": payload.get("campaignId", "")},
            )
        ]

    def send(self, conversation_id: str, text: str) -> SendResult:
        # 表单渠道没有回消息通道：页面上直接展示，无需外发
        return SendResult(ok=True, provider_msg_id="", detail="rendered_on_page")

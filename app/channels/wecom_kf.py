"""微信客服（kf）适配器骨架 —— 权限到位后填实现，现在只保证"不返工"。

约束（决定了本文件为什么是拉取式而不是推送式）：
- kf 只能由**客户主动发起**会话，不能主动加好友；
- 回调只推"有新消息"事件，消息体要用 sync_msg 拉取；
- 消息有保留期，所以必须"先落库后处理"。

当前状态：WECOM_TOKEN/AES_KEY 未配置 → 路由返回 503，本类不被实例化。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List

from app.channels.base import (
    Capabilities,
    ChannelAdapter,
    FeatureDisabled,
    InboundMessage,
    SendResult,
)
from app.core.clock import now_cn
from app.core.security import verify_wecom_signature


class WeComKfAdapter(ChannelAdapter):
    channel = "wecom_kf"
    capabilities = Capabilities(
        can_read_external=True, can_add_friend=False, can_proactive=True, can_profile=True
    )

    def __init__(self, token: str = "", aes_key: str = "") -> None:
        self._token = token
        self._aes_key = aes_key

    def verify(self, payload: Dict[str, Any]) -> bool:
        if not self._token or not self._aes_key:
            raise FeatureDisabled("WECOM_TOKEN / WECOM_AES_KEY 未配置")
        return verify_wecom_signature(
            self._token,
            str(payload.get("timestamp", "")),
            str(payload.get("nonce", "")),
            str(payload.get("echostr", "")),
        )

    def parse(self, payload: Dict[str, Any]) -> List[InboundMessage]:
        if not self._aes_key:
            raise FeatureDisabled("WECOM_AES_KEY 未配置")
        # TODO(P5)：AES 解密 + sync_msg 拉取后映射为统一入站消息
        raise FeatureDisabled("kf 消息解析待权限到位后实现")

    def send(self, conversation_id: str, text: str) -> SendResult:
        raise FeatureDisabled("kf 发送待权限到位后实现")

    @staticmethod
    def new_message_id() -> str:
        return f"kf_{uuid.uuid4().hex}"

    @staticmethod
    def now() -> datetime:
        return now_cn()

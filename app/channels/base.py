"""渠道适配器抽象。

这是"权限到位后不返工"的关键：业务层只依赖统一的消息模型与这些接口，
企微（kf / 客户联系）后续只是新增一个实现，业务代码零改动。

三条硬规则：
1. 主键永不用第三方 ID —— conversation_id / message_id 都内部生成；
2. 消息双向统一模型，幂等键 = (channel, provider_msg_id)；
3. 主动触达只走 ProactiveSender，业务代码禁止直接调渠道 API。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Protocol, runtime_checkable


@dataclass(frozen=True)
class Capabilities:
    """渠道能力开关：MVP 的 h5_form 几乎没有能力，企微 kf 也只有一部分。"""

    can_read_external: bool = False   # 能否读取外部客户消息
    can_add_friend: bool = False      # 能否主动加好友/建会话
    can_proactive: bool = False       # 能否主动发起消息
    can_profile: bool = False         # 能否拉取用户资料

    def as_dict(self) -> Dict[str, bool]:
        return {
            "can_read_external": self.can_read_external,
            "can_add_friend": self.can_add_friend,
            "can_proactive": self.can_proactive,
            "can_profile": self.can_profile,
        }


@dataclass
class InboundMessage:
    """统一入站消息。provider_msg_id 是幂等键的一半。"""

    channel: str
    provider_msg_id: str
    content: str
    occurred_at: datetime
    channel_user_id: str = ""
    campaign_id: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SendResult:
    ok: bool
    provider_msg_id: str = ""
    detail: str = ""


class FeatureDisabled(RuntimeError):
    """能力/权限未就绪时统一抛这个，由路由层转成 feature_disabled 响应。"""


@runtime_checkable
class ChannelAdapter(Protocol):
    channel: str
    capabilities: Capabilities

    def verify(self, payload: Dict[str, Any]) -> bool:
        """校验来源可信（签名 / 表单 token）。"""

    def parse(self, payload: Dict[str, Any]) -> List[InboundMessage]:
        """把渠道载荷解析成统一入站消息（可 0..n 条）。"""

    def send(self, conversation_id: str, text: str) -> SendResult:
        """回消息给该会话。"""

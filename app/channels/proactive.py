"""主动触达接口与 Noop 实现。

企微权限未到位前，任何"主动加好友 / 主动发消息"都必须走这里并得到 feature_disabled，
不允许业务代码直接调渠道 API —— 否则权限到位后要满仓改。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass
class ProactiveResult:
    ok: bool
    status: str
    detail: str = ""


@runtime_checkable
class ProactiveSender(Protocol):
    def add_contact(self, channel_user_id: str, campaign_id: str) -> ProactiveResult:
        ...

    def send_text(self, channel_user_id: str, text: str) -> ProactiveResult:
        ...


class NoopProactiveSender:
    """MVP 实现：一律返回 feature_disabled，并说明原因。"""

    def __init__(self, reason: str = "wecom 权限未就绪（企业认证/客户联系未开通）") -> None:
        self._reason = reason

    def add_contact(self, channel_user_id: str, campaign_id: str) -> ProactiveResult:
        return ProactiveResult(ok=False, status="feature_disabled", detail=self._reason)

    def send_text(self, channel_user_id: str, text: str) -> ProactiveResult:
        return ProactiveResult(ok=False, status="feature_disabled", detail=self._reason)

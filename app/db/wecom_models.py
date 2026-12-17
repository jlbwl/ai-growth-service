"""微信客服（kf）接入新增的两张表（与 models.py 同库同 Base，独立文件便于按渠道演进）。

为什么入站消息要单独落一张队列表，而不是直接写 `messages`：
- 企微回调只推"有新消息"，正文要随即用 `sync_msg` 拉；拉回来的消息有服务端保留期，
  必须先落库再处理，否则进程重启/处理失败就永久丢了；
- `messages` 是"会话内容"（AI 已答/客服已答），这张表是"待处理队列"，
  状态机（pending → done/skipped/failed）与重试都在这里，两者职责不同；
- 幂等键仍是企微 `msgid`：回调重推、sync_msg 重复拉都只会落一行。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, BigInteger, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import now_cn
from app.db.models import Base


class WeComKfInbound(Base):
    """一条从 sync_msg 拉到、尚未（或已经）处理的客户消息。"""

    __tablename__ = "wecom_kf_inbound"

    # 企微 msgid：天然幂等键，重推/重复拉只落一行
    msgid: Mapped[str] = mapped_column(String(128), primary_key=True)
    open_kfid: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    # 客户在微信客服里的外部 id（企微侧标识，不是手机号）
    external_userid: Mapped[str] = mapped_column(String(128), nullable=False, default="", index=True)
    msgtype: Mapped[str] = mapped_column(String(24), nullable=False, default="text")
    # 3 客户 / 4 系统 / 5 接待人员；只有 3 会触发 AI 回复
    origin: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    raw: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    send_time: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    # pending / done / skipped / failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    conversation_id: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    error: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=now_cn)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class WeComKfCursor(Base):
    """sync_msg 的游标：按客服账号维度持久化，重启后从原位置继续拉。"""

    __tablename__ = "wecom_kf_cursors"

    open_kfid: Mapped[str] = mapped_column(String(64), primary_key=True)

    cursor: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_cn, onupdate=now_cn
    )

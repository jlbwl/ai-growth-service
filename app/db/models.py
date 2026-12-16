"""growth 侧数据模型（独立库，绝不与 promo 共库）。

设计原则（对齐 P1 清单 / 契约）：
- 主键永不用第三方 ID：conversations/messages 用内部 id，第三方 id 只作可空列；
- 消息双向统一模型，幂等键 = (channel, provider_msg_id)，企微重推/重复拉取靠它兜住；
- leads 只存渠道归因与合规凭证，不存业绩归属；
- outbox 保存待推 promo 的事件，promo 侧的 event_outbox 是另一套（那是它推给我们的），两者不要混。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.clock import now_cn


def utcnow() -> datetime:
    """历史别名：保留名字但改为东八区口径，避免遗漏的 default 仍走 UTC。"""
    return now_cn()


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # 第三方侧用户标识（未来企微 external_userid / kf 外部 id），MVP 为空
    channel_user_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    campaign_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open")
    lead_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    last_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # 站内 AI 答疑：会话来自页面（web），转人工时间单独记，便于运营挑出待接手的会话
    handoff_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # 来源 IP 的不可逆摘要（只做风控复核，不存原始 IP）
    client_ip_hash: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        # 幂等键：同一渠道同一条外部消息只落一次（企微会重推、kf 会重复拉）
        UniqueConstraint("channel", "provider_msg_id", name="uniq_message_provider"),
    )

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(48), ForeignKey("conversations.id"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # inbound / outbound
    provider_msg_id: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    raw_payload: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # AI 答疑的可追溯键：一次问答一个 trace，入站与出站消息共用同一个值
    trace_id: Mapped[Optional[str]] = mapped_column(String(48), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Lead(Base):
    __tablename__ = "leads"
    # 两道去重键：
    # 1) (channel, request_id) 同一次提交的重试（NULL 不参与唯一）
    # 2) (channel, campaign_id, phone_hash) 同人同渠道同活动只留一条；phone_hash 为 NULL 时不参与
    __table_args__ = (
        UniqueConstraint("channel", "request_id", name="uniq_lead_channel_request"),
        UniqueConstraint(
            "channel", "campaign_id", "phone_hash", name="uniq_lead_channel_campaign_phone"
        ),
    )

    # leadId 由本系统生成（lead_<ts>_<rand>），与 promo 侧同名字段一一对应
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    phone_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    phone_tail: Mapped[str] = mapped_column(String(4), nullable=False, default="")
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    campaign_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 渠道参数验签结果：off / valid / invalid / missing（见 core/signing.py）
    sign_status: Mapped[str] = mapped_column(String(16), nullable=False, default="off")

    consent_version: Mapped[str] = mapped_column(String(32), nullable=False)
    consent_text_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    consent_source: Mapped[str] = mapped_column(String(24), nullable=False)
    consent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consent_revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    consent_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    consent_user_agent: Mapped[str] = mapped_column(String(512), nullable=False, default="")

    match_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    lead_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    promo_user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_first_touch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # 与 promo 的同步状态：pending / synced / failed（失败可重试，不丢线索）
    promo_sync_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    promo_sync_error: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    promo_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # 由 promo 事件回填：留资之后是否注册 / 是否首次审核通过（转化漏斗的右侧）
    registered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    first_approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    expire_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class OutboxEvent(Base):
    """待推送/待处理事件的本地队列（进程重启不丢）。"""

    __tablename__ = "outbox_events"
    __table_args__ = (UniqueConstraint("event_type", "aggregate_id", name="uniq_outbox_aggregate"),)

    seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class PullCursor(Base):
    """拉取 promo 事件用的游标与一致快照上界。"""

    __tablename__ = "pull_cursors"

    name: Mapped[str] = mapped_column(String(48), primary_key=True)
    cursor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    upper_bound: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class InboundEvent(Base):
    """从 promo 拉来的事件原始事实（只增不改），用于线索回填与重放。

    主键是 promo 的 `event_outbox.seq`：天然递增且全局唯一，
    重复拉取同一 seq 直接跳过，所以 `cursor=0` 重放是安全的。
    """

    __tablename__ = "inbound_events"

    promo_seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=False
    )
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    occurred_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    payload: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class AiTrace(Base):
    """一次 AI 问答的可追溯记录（问题、命中知识条目、校验结果、是否转人工、耗时、模型）。

    为什么不只落 messages：messages 是"用户看到的内容"，而这里要回答的是
    "系统为什么这么答"——命中哪条知识、第几层防线拦下的、用的哪个模型。
    问题原文会先把手机号等 PII 打码再落库，日志里一律不出现原文。
    """

    __tablename__ = "ai_traces"

    trace_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    message_id: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    question_redacted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 命中/引用的知识条目 id，按分数排序；空数组表示未召回
    kb_ids: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    top_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # ok / demo / input_blocked / no_recall / low_confidence / output_invalid / llm_error
    guard_stage: Mapped[str] = mapped_column(String(24), nullable=False, default="ok")
    blocked_reason: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    handoff: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # live（真实模型）/ demo（未开启，固定话术）
    mode: Mapped[str] = mapped_column(String(12), nullable=False, default="demo")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class HumanTask(Base):
    """转人工任务：AI 答不了/不该答的问题进这里，由运营接手。"""

    __tablename__ = "human_tasks"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    trace_id: Mapped[str] = mapped_column(String(48), nullable=False, default="", index=True)
    # input:commission / no_recall / output_invalid / llm_error ...
    reason: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    question_redacted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)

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
    Index,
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
    # 上下文清空标记：结束咨询/交还 AI 时写入，recent_history 只取该时刻之后的消息，
    # 这样"清空上下文"不需要删历史消息（keep-alive 与审计都要留痕）
    context_reset_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # 微信客服「账号内换人设」：客户不切客服账号，只把本轮 System Prompt 换成对应话题那套。
    # persona 存本轮生效的人设（onboarding / service），空串=沿用账号默认；
    # persona_switched_at 是最近一次切换时刻（粘性窗口从这里算），persona_switches 是累计切换次数（防横跳）。
    persona: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    persona_switched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    persona_switches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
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
    # 聊天内双确认留资：用户那条含号码的入站消息上挂一份原值（正文仍是掩码），
    # 同意后立刻清空。全库只有这一处保留，且只保留到用户确认/过期为止。
    phone_e164: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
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

    # 跟进闭环：状态由 promo 管理端经内部接口维护，growth 是唯一事实源。
    # 0 待跟进 / 1 跟进中 / 2 已转化 / 3 已流失；撤回后的线索不允许再跟进。
    follow_status: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    last_follow_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    expire_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class LeadFollowLog(Base):
    """一次人工跟进记录（谁、用什么方式、说了什么、下次何时再联系）。

    跟进内容是个人信息，只在管理端抽屉里按需展示；`content` 为明文，
    不复制进日志、不下发给其它端。撤回后的线索不得再新增跟进。
    """

    __tablename__ = "lead_follow_logs"
    __table_args__ = (
        Index("idx_lead_follow_log_lead_time", "lead_id", "created_at"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    lead_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 电话 / 微信 / 其他（与 promo 管理端的下拉口径一致）
    follow_type: Mapped[str] = mapped_column(String(16), nullable=False, default="其他")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    next_follow_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class OutboxEvent(Base):
    """【已废弃，仅保留表结构】待推送/待处理事件的本地队列。

    .. deprecated::
        本系统从未向该表写入、也从未消费它（与 promo 的 `event_outbox` 是两套东西，
        后者由 growth 主动拉取，落在 `inbound_events`）。代码里保留模型只为让
        `Base.metadata` 与线上既有表对齐；**不要新增读写**。确认线上无残留写入后，
        随下一次迁移删除该表与模型（见 README「废弃表」）。
    """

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


class LeadRevocation(Base):
    """撤回同意 / 账号注销的处置审计：先标记、后清理，两步都能单独核对。

    - `marked_at` 一定有值：墓碑（`leads.consent_revoked_at` + `lead_status=revoked`）
      与这条审计在同一事务里先提交，所以即使后续清理失败，线索也不会再被联系/匹配；
    - `pii_cleared_at` 为空表示清理未完成（可重试），`status=cleanup_failed` 并记录
      错误类型（不记字段值）；
    - `cleared_fields` 只存字段名，绝不存字段值。
    """

    __tablename__ = "lead_revocations"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    lead_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # promo_admin（管理端发起）/ user.deleted（promo 注销事件）/ internal（内部重试）
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="internal")
    operator: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # marked / cleared / cleanup_failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="marked")
    marked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    pii_cleared_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cleared_fields: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    error: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class IdentityBinding(Base):
    """渠道用户 → promo 账号的绑定（仅在短信验证通过后写入）。

    只存 promo 回传的 userId 与验证结果，不存手机号明文；手机号只短暂挂在
    `messages.phone_e164` 上，验证成功/放弃后立刻清空（与聊天留资同一策略）。
    同一渠道用户只保留一行：重复验证幂等更新，换号覆盖并写 `identity_binding_events`。
    """

    __tablename__ = "identity_bindings"
    __table_args__ = (
        # 唯一键用大小写敏感的 sha256(channel + \0 + channel_user_id)，
        # 不用 (channel, channel_user_id)：库默认 utf8mb4_unicode_ci 不区分大小写，
        # 而企微 external_userid 区分大小写，否则改个大小写就能命中别人的绑定。
        UniqueConstraint("channel_user_key", name="uniq_identity_binding_channel_user_key"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # 企微 external_userid / 站内 visitorId（无 visitorId 时回落 conv:<会话id>）
    channel_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # sha256(f"{channel}\0{channel_user_id}")，只用于大小写敏感的等值查找与唯一约束
    channel_user_key: Mapped[str] = mapped_column(String(64), nullable=False)
    promo_user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    phone_tail: Mapped[str] = mapped_column(String(4), nullable=False, default="")
    # active / unbound
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    unbound_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # chat_verify：只允许对话内短信验证建立绑定
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="chat_verify")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class IdentityBindingEvent(Base):
    """绑定变更审计：谁（渠道+渠道用户）、对哪个 promo 账号、何时、做了什么。

    只存 userId 与手机号后四位，不存明文；`old/new` 同时记录才能还原"换号覆盖"。
    """

    __tablename__ = "identity_binding_events"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    binding_id: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    channel_user_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # bind / rebind / verify / unbind
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    old_promo_user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    new_promo_user_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    phone_tail: Mapped[str] = mapped_column(String(4), nullable=False, default="")
    # 来源渠道（wecom_kf / web）
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class IdentityChallenge(Base):
    """一次"验证手机号 → 收短信码 → 校验"的挑战（有序状态机）。

    手机号明文不落这张表：只保存 `phone_message_id` 指向那条入站消息，
    真正的号码在 `messages.phone_e164`，验证成功/超时/放弃后立即清空。
    `expires_at` 同时约束"等待手机号"和"等待验证码"两个阶段，
    避免用户隔天回来还能消费旧挑战。
    """

    __tablename__ = "identity_challenges"
    __table_args__ = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    channel_user_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    channel_user_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    conversation_id: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    phone_message_id: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    phone_tail: Mapped[str] = mapped_column(String(4), nullable=False, default="")
    # awaiting_phone / awaiting_code / verified / not_registered / expired / superseded
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="awaiting_phone")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    send_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class KbEntryRecord(Base):
    """知识库草稿条目（管理端可编辑；未发布前不影响线上答疑）。

    `kb_versions` / `kb_version_entries` 保存不可变快照：答疑只读最新已发布快照，
    因此「保存草稿」与「点发布生效」是两个明确分离的动作；历史的每一版都能回看内容。
    """

    __tablename__ = "kb_entries"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    domains: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    keywords: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class KbVersion(Base):
    """已发布的知识库版本（版本号形如 kb-YYYY-MM-DD.N，只增不改）。

    主键用自增 `seq` 而不是版本号：判断"最新一版"必须依赖单调序号，
    按字符串排序在 `.10` 与 `.2` 之间会出错，按时间排序又会被时钟回拨影响。
    """

    __tablename__ = "kb_versions"

    seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    entry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    published_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class KbVersionEntry(Base):
    """版本快照里的单条知识（含 enabled：历史版本完整可回看）。"""

    __tablename__ = "kb_version_entries"
    __table_args__ = (
        UniqueConstraint("version", "entry_id", name="uniq_kb_version_entry"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    entry_id: Mapped[str] = mapped_column(String(48), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    domains: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    keywords: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class InternalNonce(Base):
    """入站 internal 调用的 nonce 去重（跨进程）。

    与 promo 侧的 Redis SETNX 等价：服务间鉴权必须挡住 600s 内的重放，
    而 growth 无 Redis，用数据库唯一键实现，过期行顺手清理。
    """

    __tablename__ = "internal_nonces"

    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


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
    # 本次回答依据的知识库版本（kb-YYYY-MM-DD.N）；配合版本快照可追溯任意一天的答案口径
    kb_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    top_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # ok / demo / input_blocked / no_recall / low_confidence / output_invalid / llm_error
    guard_stage: Mapped[str] = mapped_column(String(24), nullable=False, default="ok")
    blocked_reason: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    handoff: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # live（真实模型）/ demo（未开启，固定话术）
    mode: Mapped[str] = mapped_column(String(12), nullable=False, default="demo")
    # 本轮实际生效的人设（onboarding / service）；站内 h5 只有一套人设，为空串
    persona: Mapped[str] = mapped_column(String(16), nullable=False, default="")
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

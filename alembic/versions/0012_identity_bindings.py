"""对话内身份验证与佣金查询：绑定 / 审计 / 挑战

Revision ID: 0012_identity_bindings
Revises: 0011_lead_revocations
Create Date: 2026-12-17

三张表分工（均显式 utf8mb4 / utf8mb4_unicode_ci）：
- identity_bindings：渠道 + 渠道用户 → promo_user_id，只存验证结果，不存手机号；
- identity_binding_events：绑定变更审计（bind/rebind/verify/unbind），保留 old/new；
- identity_challenges：一次验证流程的状态机，手机号明文只在 messages.phone_e164，
  这里只存 phone_message_id 与后四位，验证成功/超时/放弃后清空那条消息上的原文。

迁移只前进；全新库上 Base.metadata.create_all 可能已建表，先查存在性再建。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_identity_bindings"
down_revision = "0011_lead_revocations"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _index_exists(table: str, index: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(idx["name"] == index for idx in inspector.get_indexes(table))


def upgrade() -> None:
    if not _table_exists("identity_bindings"):
        op.create_table(
            "identity_bindings",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("channel_user_id", sa.String(length=128), nullable=False),
            # 大小写敏感的等值查找键；库默认 utf8mb4_unicode_ci 会忽略大小写，
            # 而企微 external_userid 区分大小写，不能直接用 channel_user_id 做唯一键
            sa.Column("channel_user_key", sa.String(length=64), nullable=False),
            sa.Column("promo_user_id", sa.String(length=100), nullable=False),
            sa.Column("phone_tail", sa.String(length=4), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
            sa.Column("verified_at", sa.DateTime(), nullable=False),
            sa.Column("unbound_at", sa.DateTime(), nullable=True),
            sa.Column("source", sa.String(length=24), nullable=False, server_default="chat_verify"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "channel_user_key", name="uniq_identity_binding_channel_user_key"
            ),
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    if not _index_exists("identity_bindings", "ix_identity_bindings_channel"):
        op.create_index("ix_identity_bindings_channel", "identity_bindings", ["channel"])
    if not _index_exists("identity_bindings", "ix_identity_bindings_status"):
        op.create_index("ix_identity_bindings_status", "identity_bindings", ["status"])

    if not _table_exists("identity_binding_events"):
        op.create_table(
            "identity_binding_events",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("binding_id", sa.String(length=48), nullable=False),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("channel_user_id", sa.String(length=128), nullable=False),
            sa.Column("action", sa.String(length=16), nullable=False),
            sa.Column("old_promo_user_id", sa.String(length=100), nullable=True),
            sa.Column("new_promo_user_id", sa.String(length=100), nullable=True),
            sa.Column("phone_tail", sa.String(length=4), nullable=False, server_default=""),
            sa.Column("source", sa.String(length=24), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    if not _index_exists("identity_binding_events", "ix_identity_binding_events_binding_id"):
        op.create_index(
            "ix_identity_binding_events_binding_id", "identity_binding_events", ["binding_id"]
        )
    if not _index_exists(
        "identity_binding_events", "ix_identity_binding_events_channel_user_id"
    ):
        op.create_index(
            "ix_identity_binding_events_channel_user_id",
            "identity_binding_events",
            ["channel_user_id"],
        )

    if not _table_exists("identity_challenges"):
        op.create_table(
            "identity_challenges",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("channel_user_id", sa.String(length=128), nullable=False),
            sa.Column("channel_user_key", sa.String(length=64), nullable=False),
            sa.Column("conversation_id", sa.String(length=48), nullable=False, server_default=""),
            sa.Column("phone_message_id", sa.String(length=48), nullable=True),
            sa.Column("phone_tail", sa.String(length=4), nullable=False, server_default=""),
            sa.Column(
                "status", sa.String(length=16), nullable=False, server_default="awaiting_phone"
            ),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("send_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_sent_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    if not _index_exists("identity_challenges", "ix_identity_challenges_channel"):
        op.create_index("ix_identity_challenges_channel", "identity_challenges", ["channel"])
    if not _index_exists(
        "identity_challenges", "ix_identity_challenges_channel_user_id"
    ):
        op.create_index(
            "ix_identity_challenges_channel_user_id",
            "identity_challenges",
            ["channel_user_id"],
        )
    if not _index_exists(
        "identity_challenges", "ix_identity_challenges_channel_user_key"
    ):
        op.create_index(
            "ix_identity_challenges_channel_user_key",
            "identity_challenges",
            ["channel_user_key"],
        )


def downgrade() -> None:
    # 与仓库约定一致：迁移只前进；回滚请从发布前的库快照恢复
    raise RuntimeError("禁止 downgrade：身份绑定表只前进，请从发布前快照恢复")

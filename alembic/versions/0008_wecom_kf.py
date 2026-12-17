"""微信客服（kf）接入：入站消息队列 + sync_msg 游标

Revision ID: 0008_wecom_kf
Revises: 0007_kb_store
Create Date: 2026-12-17

为什么不直接写 `messages`：企微回调只推"有新消息"，正文要随即用 `sync_msg` 拉；
消息有服务端保留期，必须"先落库后处理"。这张队列表承担状态机（pending/done/skipped/failed）
与重放，`messages` 只保留"真的发给客户的对话内容"，两者职责不同。

幂等：`msgid` 直接做主键，回调重推、sync_msg 重复拉都只落一行。
游标按 `open_kfid` 维度持久化，进程重启后从原位置继续，不需要"重拉全量"。

可重复执行：0001 基线用 `Base.metadata.create_all()` 建表，全新库上本迁移的表可能已存在，
因此所有动作先查存在性（与 0006 一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_wecom_kf"
down_revision = "0007_kb_store"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _index_exists(table: str, index: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(idx["name"] == index for idx in inspector.get_indexes(table))


def upgrade() -> None:
    if not _table_exists("wecom_kf_inbound"):
        op.create_table(
            "wecom_kf_inbound",
            sa.Column("msgid", sa.String(length=128), primary_key=True),
            sa.Column("open_kfid", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("external_userid", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("msgtype", sa.String(length=24), nullable=False, server_default="text"),
            sa.Column("origin", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("raw", sa.JSON(), nullable=True),
            sa.Column("send_time", sa.BigInteger(), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("conversation_id", sa.String(length=48), nullable=False, server_default=""),
            sa.Column("error", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("processed_at", sa.DateTime(), nullable=True),
        )
    for index, column in (
        ("ix_wecom_kf_inbound_open_kfid", "open_kfid"),
        ("ix_wecom_kf_inbound_external_userid", "external_userid"),
        ("ix_wecom_kf_inbound_status", "status"),
    ):
        if not _index_exists("wecom_kf_inbound", index):
            op.create_index(index, "wecom_kf_inbound", [column])

    if not _table_exists("wecom_kf_cursors"):
        op.create_table(
            "wecom_kf_cursors",
            sa.Column("open_kfid", sa.String(length=64), primary_key=True),
            sa.Column("cursor", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

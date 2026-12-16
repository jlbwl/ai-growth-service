"""站内 AI 答疑：ai_traces / human_tasks + messages.trace_id + conversations 转人工字段

Revision ID: 0006_ai_qa
Revises: 0005_inbound_events
Create Date: 2026-12-16

为什么新建两张表而不是把信息塞进 messages.raw_payload：
- `ai_traces` 回答的是"系统为什么这么答"（命中知识条目、第几层防线拦下、耗时、模型），
  每条回复都要能单独追溯；塞进消息的 JSON 里既查不了也统计不了拦截率；
- `human_tasks` 是运营的工作队列（pending/…），与消息不是一一对应，需要自己的状态机。

`messages.trace_id` 只做关联键：同一次问答的入站与出站消息共用它，便于把
"用户问了什么"和"我们答了什么、凭什么答"串起来。

`conversations.client_ip_hash` 存不可逆摘要而不是原始 IP：只用于风控复核，
不在业务库里积累可直接定位个人的字段。

可重复执行：基线 0001 是 `Base.metadata.create_all()`（用当前模型建表），
在全新库上会把本迁移的表/列一并建出来；这里所有动作都先查存在性再执行，
保证"全新库"与"已有生产库"两条路径都能跑通（与 0004 的处理方式一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_ai_qa"
down_revision = "0005_inbound_events"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _column_exists(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def _index_exists(table: str, index: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(idx["name"] == index for idx in inspector.get_indexes(table))


def upgrade() -> None:
    if not _table_exists("ai_traces"):
        op.create_table(
            "ai_traces",
            sa.Column("trace_id", sa.String(length=48), primary_key=True),
            sa.Column("conversation_id", sa.String(length=48), nullable=False),
            sa.Column("message_id", sa.String(length=48), nullable=False, server_default=""),
            sa.Column("question_redacted", sa.Text(), nullable=False),
            sa.Column("kb_ids", sa.JSON(), nullable=True),
            sa.Column("top_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("guard_stage", sa.String(length=24), nullable=False, server_default="ok"),
            sa.Column("blocked_reason", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("handoff", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("model", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("mode", sa.String(length=12), nullable=False, server_default="demo"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    if not _index_exists("ai_traces", "ix_ai_traces_conversation_id"):
        op.create_index("ix_ai_traces_conversation_id", "ai_traces", ["conversation_id"])

    if not _table_exists("human_tasks"):
        op.create_table(
            "human_tasks",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("conversation_id", sa.String(length=48), nullable=False),
            sa.Column("trace_id", sa.String(length=48), nullable=False, server_default=""),
            sa.Column("reason", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("question_redacted", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    for index, column in (
        ("ix_human_tasks_conversation_id", "conversation_id"),
        ("ix_human_tasks_trace_id", "trace_id"),
        ("ix_human_tasks_status", "status"),
    ):
        if not _index_exists("human_tasks", index):
            op.create_index(index, "human_tasks", [column])

    if not _column_exists("messages", "trace_id"):
        with op.batch_alter_table("messages") as batch:
            batch.add_column(sa.Column("trace_id", sa.String(length=48), nullable=True))
    if not _index_exists("messages", "ix_messages_trace_id"):
        op.create_index("ix_messages_trace_id", "messages", ["trace_id"])

    if not _column_exists("conversations", "handoff_at"):
        with op.batch_alter_table("conversations") as batch:
            batch.add_column(sa.Column("handoff_at", sa.DateTime(), nullable=True))
    if not _column_exists("conversations", "client_ip_hash"):
        with op.batch_alter_table("conversations") as batch:
            batch.add_column(
                sa.Column("client_ip_hash", sa.String(length=32), nullable=False, server_default="")
            )


def downgrade() -> None:
    if _column_exists("conversations", "client_ip_hash"):
        with op.batch_alter_table("conversations") as batch:
            batch.drop_column("client_ip_hash")
    if _column_exists("conversations", "handoff_at"):
        with op.batch_alter_table("conversations") as batch:
            batch.drop_column("handoff_at")
    if _index_exists("messages", "ix_messages_trace_id"):
        op.drop_index("ix_messages_trace_id", table_name="messages")
    if _column_exists("messages", "trace_id"):
        with op.batch_alter_table("messages") as batch:
            batch.drop_column("trace_id")
    for index in ("ix_human_tasks_status", "ix_human_tasks_trace_id", "ix_human_tasks_conversation_id"):
        if _index_exists("human_tasks", index):
            op.drop_index(index, table_name="human_tasks")
    if _table_exists("human_tasks"):
        op.drop_table("human_tasks")
    if _index_exists("ai_traces", "ix_ai_traces_conversation_id"):
        op.drop_index("ix_ai_traces_conversation_id", table_name="ai_traces")
    if _table_exists("ai_traces"):
        op.drop_table("ai_traces")

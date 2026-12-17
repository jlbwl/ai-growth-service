"""会话上下文清空标记（结束咨询 / 人工超时交还 AI 共用）

Revision ID: 0009_conv_context
Revises: 0008_wecom_kf
Create Date: 2026-12-17

为什么加一列而不是删消息：
- 历史消息是审计与运营复盘的依据，删了就没了；
- "清空上下文"只需要一个时间水位线：`recent_history()` 只取 `occurred_at >= context_reset_at`
  的消息，模型看不到旧内容，但数据仍在。

可重复执行：0001 基线用 `Base.metadata.create_all()` 建表，全新库上该列可能已存在，
因此先查存在性再添加（与 0008 的做法一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_conv_context"
down_revision = "0008_wecom_kf"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    if not _column_exists("conversations", "context_reset_at"):
        op.add_column(
            "conversations", sa.Column("context_reset_at", sa.DateTime(), nullable=True)
        )


def downgrade() -> None:
    if _column_exists("conversations", "context_reset_at"):
        op.drop_column("conversations", "context_reset_at")

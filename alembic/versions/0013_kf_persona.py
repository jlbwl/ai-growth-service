"""微信客服「账号内换人设」状态：persona / persona_switched_at / persona_switches

Revision ID: 0013_kf_persona
Revises: 0012_identity_bindings
Create Date: 2026-12-17

为什么存在会话上：跨账号转接做不到（实测见 app/services/persona_router.py 顶部），
客户留在当前对话框，只能按本轮话题换 System Prompt；换完要记住"现在用的是哪套人设"、
"什么时候换的"（30 分钟粘性窗口）、"一共换过几次"（超过 2 次停止自动换，回到默认人设）。
这三件事都是会话级状态，跟着 conversations 走最省事，也不用新增表。

可重复执行：0001 基线用 Base.metadata.create_all() 建表，全新库上这些列可能已存在，
因此先查存在性再添加（与 0008 / 0009 的做法一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_kf_persona"
down_revision = "0012_identity_bindings"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    if not _column_exists("conversations", "persona"):
        op.add_column(
            "conversations",
            sa.Column("persona", sa.String(length=16), nullable=False, server_default=""),
        )
    if not _column_exists("conversations", "persona_switched_at"):
        op.add_column(
            "conversations", sa.Column("persona_switched_at", sa.DateTime(), nullable=True)
        )
    if not _column_exists("conversations", "persona_switches"):
        op.add_column(
            "conversations",
            sa.Column("persona_switches", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    for column in ("persona_switches", "persona_switched_at", "persona"):
        if _column_exists("conversations", column):
            op.drop_column("conversations", column)

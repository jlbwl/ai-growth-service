"""ai_traces.persona：记录本轮实际生效的人设（onboarding / service）

Revision ID: 0015_ai_trace_persona
Revises: 0014_lead_follow
Create Date: 2026-12-18

为什么要落 trace：同一句话在两个客服账号下的正确口径不同（入驻账号不谈佣金/结算，
网络客服不引导新客注册），出问题时要能按 trace 直接看出"当时用的是哪套边界"，
而不是靠会话当前状态猜。站内 h5 只有一套人设，这一列为空串。

可重复执行：0001 基线用 `Base.metadata.create_all()` 建表，全新库上这一列可能已存在，
因此先查存在性再添加（与 0008 / 0009 / 0013 的做法一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_ai_trace_persona"
down_revision = "0014_lead_follow"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    if not _column_exists("ai_traces", "persona"):
        op.add_column(
            "ai_traces",
            sa.Column("persona", sa.String(length=16), nullable=False, server_default=""),
        )


def downgrade() -> None:
    # 与仓库约定一致：迁移只前进；回滚请从发布前的库快照恢复
    raise RuntimeError("禁止 downgrade：trace 字段只前进，请从发布前快照恢复")

"""撤回/删除审计：lead_revocations

Revision ID: 0011_lead_revocations
Revises: 0010_msg_phone
Create Date: 2026-12-17

为什么单独一张审计表：撤回是"先标记、后清理"的两步动作，必须能分别核对——
墓碑是否落下（marked_at）、PII 是否清完（pii_cleared_at）、清失败的原因（error）。
只写应用日志无法事后回答"这条线索到底清没清"。

表只存字段名与动作，不存任何字段值（手机号哈希、后四位、IP、UA 都不进审计）。

幂等：基线 0001 用 `Base.metadata.create_all()` 建表，全新库上这张表可能已经存在，
因此建表前先查 has_table；索引也先查存在性。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_lead_revocations"
down_revision = "0010_msg_phone"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _index_exists(table: str, index: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(idx["name"] == index for idx in inspector.get_indexes(table))


def upgrade() -> None:
    if not _table_exists("lead_revocations"):
        op.create_table(
            "lead_revocations",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("lead_id", sa.String(length=64), nullable=False),
            sa.Column("source", sa.String(length=24), nullable=False, server_default="internal"),
            sa.Column("operator", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("reason", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="marked"),
            sa.Column("marked_at", sa.DateTime(), nullable=False),
            sa.Column("pii_cleared_at", sa.DateTime(), nullable=True),
            sa.Column("cleared_fields", sa.JSON(), nullable=True),
            sa.Column("error", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    if not _index_exists("lead_revocations", "ix_lead_revocations_lead_id"):
        op.create_index(
            "ix_lead_revocations_lead_id", "lead_revocations", ["lead_id"], unique=False
        )


def downgrade() -> None:
    # 与仓库约定一致：迁移只前进；回滚请从发布前的库快照恢复
    raise RuntimeError("禁止 downgrade：撤回审计表只前进，请从发布前快照恢复")

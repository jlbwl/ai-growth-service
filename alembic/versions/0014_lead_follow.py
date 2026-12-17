"""线索跟进闭环：leads.follow_status / last_follow_time + lead_follow_logs

Revision ID: 0014_lead_follow
Revises: 0013_kf_persona
Create Date: 2026-12-17

为什么存在 growth：线索本体（`leads`）在 growth，promo 管理端只是展示与操作入口，
跟进状态与跟进记录必须跟着线索走，promo 通过内部接口读写，不直连本库。

状态机（只允许两个自动流转，其余靠人工）：
- 首次跟进：0 待跟进 → 1 跟进中；
- 已转化（2）/ 已流失（3）是人工终态，后续跟进只追加记录，不改状态。

撤回/删除过的线索（`lead_status=revoked` / `consent_revoked_at` 非空）不允许再跟进。

可重复执行：0001 基线用 `Base.metadata.create_all()` 建表，全新库上这些列/表可能已存在，
因此先查存在性再添加（与 0008 / 0009 / 0013 的做法一致）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_lead_follow"
down_revision = "0013_kf_persona"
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
    if not _column_exists("leads", "follow_status"):
        op.add_column(
            "leads",
            sa.Column("follow_status", sa.Integer(), nullable=False, server_default="0"),
        )
    if not _column_exists("leads", "last_follow_time"):
        op.add_column("leads", sa.Column("last_follow_time", sa.DateTime(), nullable=True))

    if not _index_exists("leads", "ix_leads_follow_status"):
        op.create_index("ix_leads_follow_status", "leads", ["follow_status"], unique=False)

    if not _table_exists("lead_follow_logs"):
        op.create_table(
            "lead_follow_logs",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("lead_id", sa.String(length=64), nullable=False),
            sa.Column("follow_type", sa.String(length=16), nullable=False, server_default="其他"),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("next_follow_time", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )

    if not _index_exists("lead_follow_logs", "idx_lead_follow_log_lead_time"):
        op.create_index(
            "idx_lead_follow_log_lead_time",
            "lead_follow_logs",
            ["lead_id", "created_at"],
            unique=False,
        )


def downgrade() -> None:
    # 与仓库约定一致：迁移只前进；回滚请从发布前的库快照恢复
    raise RuntimeError("禁止 downgrade：线索跟进表只前进，请从发布前快照恢复")

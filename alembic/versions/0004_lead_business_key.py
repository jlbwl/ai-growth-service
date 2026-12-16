"""leads 增加业务去重键 UNIQUE(channel, campaign_id, phone_hash)

Revision ID: 0004_lead_business_key
Revises: 0003_lead_sign_status
Create Date: 2026-12-16

为什么加：之前只靠 promo 回传的 leadId 判定"是不是同一条"，本地没有业务键。
一旦 promo 回传抖动或两侧 ID 分叉，同一个人在同渠道同活动被重复留资就会刷出多行，
或者反过来跨渠道被合并成一行——两条都会污染"哪个渠道带来的人多"这个唯一要回答的问题。

NULL 语义：phone_hash 允许为空（历史行 / promo 不可达时的理论情况），
MySQL 与 SQLite 的唯一索引都允许多个 NULL，因此这些行不参与该约束，不会互相冲突。

可重复执行：先查 information_schema，已存在则跳过（生产当前表为空，
但迁移要能安全重跑，例如回滚后重放）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_lead_business_key"
down_revision = "0003_lead_sign_status"
branch_labels = None
depends_on = None

INDEX_NAME = "uniq_lead_channel_campaign_phone"
TABLE = "leads"


def _index_exists() -> bool:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        # SQLite 等：靠 try/except 处理重复创建
        return False
    row = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = :t AND index_name = :i"
        ),
        {"t": TABLE, "i": INDEX_NAME},
    ).scalar()
    return bool(row)


def upgrade() -> None:
    if _index_exists():
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.create_unique_constraint(INDEX_NAME, ["channel", "campaign_id", "phone_hash"])


def downgrade() -> None:
    if not _index_exists():
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(INDEX_NAME, type_="unique")

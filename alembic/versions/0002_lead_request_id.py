"""leads 增加提交幂等键 request_id + UNIQUE(channel, request_id)

Revision ID: 0002_lead_request_id
Revises: 0001_baseline
Create Date: 2026-12-16

背景：留资页重复点击会生成两条线索（每次新 leadId），promo 侧靠
uniq_lead_source_phone_channel_campaign 只留一行，两侧行数与 ID 都对不上。
这里以 (channel, request_id) 作幂等键：同一渠道同一个 requestId 只保留一条。

request_id 允许 NULL（历史数据与不带 requestId 的调用），MySQL 与 SQLite
的唯一索引都允许多个 NULL，因此不影响存量行。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_lead_request_id"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("request_id", sa.String(length=64), nullable=True))
        batch.create_unique_constraint("uniq_lead_channel_request", ["channel", "request_id"])


def downgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.drop_constraint("uniq_lead_channel_request", type_="unique")
        batch.drop_column("request_id")

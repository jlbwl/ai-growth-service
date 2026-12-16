"""inbound_events 表 + leads 增加 registered_at / first_approved_at

Revision ID: 0005_inbound_events
Revises: 0004_lead_business_key
Create Date: 2026-12-16

为什么新建表而不复用 outbox_events：`outbox_events` 是本系统**发出**的事件队列
（有 published_at / attempts / 唯一键 (event_type, aggregate_id)），语义是"待推送"；
promo 拉来的事件是"已发生的事实"，只增不改、键是对方的 seq，两者混用会互相污染。

registered_at / first_approved_at 让"某条线索后来注册了没有"可直接在 leads 上查到，
不必每次回查 promo。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_inbound_events"
down_revision = "0004_lead_business_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inbound_events",
        sa.Column("promo_seq", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("event_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("event_type", sa.String(length=48), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_inbound_events_event_type", "inbound_events", ["event_type"])
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("registered_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("first_approved_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("first_approved_at")
        batch.drop_column("registered_at")
    op.drop_index("ix_inbound_events_event_type", table_name="inbound_events")
    op.drop_table("inbound_events")

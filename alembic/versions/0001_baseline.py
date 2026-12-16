"""baseline：conversations / messages / leads / outbox_events / pull_cursors

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-16

说明：基线直接以模型 metadata 建表，保证"迁移建出来的表"与"ORM 认为的表"永远一致；
后续增量变更请一律走 autogenerate + 人工复核，不要把新表再塞进这里。
"""

from __future__ import annotations

from alembic import op

from app.db.models import Base

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    # 反向顺序删除，避免外键依赖报错
    Base.metadata.drop_all(bind=op.get_bind())

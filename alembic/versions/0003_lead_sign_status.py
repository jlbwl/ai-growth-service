"""leads 增加 sign_status：记录渠道参数验签结果

Revision ID: 0003_lead_sign_status
Revises: 0002_lead_request_id
Create Date: 2026-12-16

背景：`ch`（query）与 `campaign_id`（路径）都是明文，可被改写以污染渠道 ROI。
三者取值：
- off     ：未开启验签（LEAD_PARAM_SIGN_MODE=off）
- valid   ：签名校验通过
- missing ：链接没带 sig（历史物料）
- invalid ：带了 sig 但与 (campaign_id, ch, exp) 不匹配
默认 'off' 保证存量行语义正确（它们都产生于开启验签之前）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_lead_sign_status"
down_revision = "0002_lead_request_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(
            sa.Column("sign_status", sa.String(length=16), nullable=False, server_default="off")
        )


def downgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("sign_status")

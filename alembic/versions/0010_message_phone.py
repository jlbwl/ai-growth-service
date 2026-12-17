"""聊天内双确认留资：messages.phone_e164

Revision ID: 0010_msg_phone
Revises: 0009_conv_context
Create Date: 2026-12-17

只加一列：识别到号码的那条入站消息上挂原值（正文仍按掩码落库），
同意后立刻清空。这样"待确认号码"只有一份、且属于用户自己那条消息，
不额外维护一张待确认表，也不会出现"消息里一份、状态表里一份"的双份明文。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_msg_phone"
down_revision = "0009_conv_context"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    if not _column_exists("messages", "phone_e164"):
        op.add_column("messages", sa.Column("phone_e164", sa.String(length=16), nullable=True))


def downgrade() -> None:
    if _column_exists("messages", "phone_e164"):
        op.drop_column("messages", "phone_e164")

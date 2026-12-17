"""知识库落库：草稿表 / 版本快照表 / 入站 nonce + ai_traces.kb_version

Revision ID: 0007_kb_store
Revises: 0006_ai_qa
Create Date: 2026-12-17

设计要点：
- `kb_entries` 是**草稿**（管理端编辑），`kb_versions` + `kb_version_entries` 是
  **不可变快照**；线上答疑只读最新已发布快照，所以"保存"与"发布"是两个动作；
- 初始种子由应用启动时的 `ensure_kb_seeded()` 从 `app/knowledge/kb_v1.json` 灌入，
  不在迁移里做数据写入：迁移只改结构，数据可重放且与仓库文件保持同源；
- `internal_nonces` 承担入站 HMAC 的 nonce 去重（promo 用 Redis，growth 无 Redis，用唯一键）；
- `ai_traces.kb_version` 记录"这次回答基于哪一版"，配合版本快照可追溯历史口径。

可重复执行：全新库由 0001 的 `Base.metadata.create_all()` 建出这些表，这里所有动作
先查存在性再执行（与 0006 一致），保证"全新库"与"已有生产库"两条路径都能跑通。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_kb_store"
down_revision = "0006_ai_qa"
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
    if not _table_exists("kb_entries"):
        op.create_table(
            "kb_entries",
            sa.Column("id", sa.String(length=48), primary_key=True),
            sa.Column("title", sa.String(length=120), nullable=False, server_default=""),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("domains", sa.JSON(), nullable=True),
            sa.Column("keywords", sa.JSON(), nullable=True),
            sa.Column("source", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("updated_by", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

    if not _table_exists("kb_versions"):
        op.create_table(
            "kb_versions",
            sa.Column(
                "seq",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                primary_key=True,
                autoincrement=True,
            ),
            sa.Column("version", sa.String(length=32), nullable=False),
            sa.Column("entry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("note", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("published_by", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("published_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("version", name="uniq_kb_versions_version"),
        )
    if not _index_exists("kb_versions", "ix_kb_versions_version"):
        op.create_index("ix_kb_versions_version", "kb_versions", ["version"])

    if not _table_exists("kb_version_entries"):
        op.create_table(
            "kb_version_entries",
            sa.Column(
                "id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                primary_key=True,
                autoincrement=True,
            ),
            sa.Column("version", sa.String(length=32), nullable=False),
            sa.Column("entry_id", sa.String(length=48), nullable=False),
            sa.Column("title", sa.String(length=120), nullable=False, server_default=""),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("domains", sa.JSON(), nullable=True),
            sa.Column("keywords", sa.JSON(), nullable=True),
            sa.Column("source", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
            sa.UniqueConstraint("version", "entry_id", name="uniq_kb_version_entry"),
        )
    if not _index_exists("kb_version_entries", "ix_kb_version_entries_version"):
        op.create_index("ix_kb_version_entries_version", "kb_version_entries", ["version"])

    if not _table_exists("internal_nonces"):
        op.create_table(
            "internal_nonces",
            sa.Column("key_id", sa.String(length=64), primary_key=True),
            sa.Column("nonce", sa.String(length=64), primary_key=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )
    if not _index_exists("internal_nonces", "ix_internal_nonces_expires_at"):
        op.create_index("ix_internal_nonces_expires_at", "internal_nonces", ["expires_at"])

    if not _column_exists("ai_traces", "kb_version"):
        with op.batch_alter_table("ai_traces") as batch:
            batch.add_column(
                sa.Column("kb_version", sa.String(length=32), nullable=False, server_default="")
            )


def downgrade() -> None:
    if _column_exists("ai_traces", "kb_version"):
        with op.batch_alter_table("ai_traces") as batch:
            batch.drop_column("kb_version")
    if _index_exists("internal_nonces", "ix_internal_nonces_expires_at"):
        op.drop_index("ix_internal_nonces_expires_at", table_name="internal_nonces")
    if _table_exists("internal_nonces"):
        op.drop_table("internal_nonces")
    if _table_exists("kb_version_entries"):
        if _index_exists("kb_version_entries", "ix_kb_version_entries_version"):
            op.drop_index("ix_kb_version_entries_version", table_name="kb_version_entries")
        op.drop_table("kb_version_entries")
    if _table_exists("kb_versions"):
        if _index_exists("kb_versions", "ix_kb_versions_version"):
            op.drop_index("ix_kb_versions_version", table_name="kb_versions")
        op.drop_table("kb_versions")
    if _table_exists("kb_entries"):
        op.drop_table("kb_entries")

"""知识库导出：种子回灌一致、输出字节稳定、meta 说明、发布失败不落文件。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.models import KbEntryRecord
from app.services import kb, kb_export, kb_store


@pytest.fixture()
def export_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """把导出落点指到临时目录，避免覆盖仓库内 kb_v1.json。"""
    shared = tmp_path / "shared" / kb_export.SEED_FILENAME
    seed = tmp_path / "window" / kb_export.SEED_FILENAME
    monkeypatch.setenv("KB_EXPORT_DIR", str(shared.parent))
    monkeypatch.setenv("KB_EXPORT_SEED_PATH", str(seed))
    get_settings.cache_clear()
    return shared, seed


def test_publish_exports_and_seed_roundtrip(db_session, export_paths) -> None:
    shared, seed = export_paths
    kb_store.ensure_kb_seeded(db_session)
    assert not shared.exists() and not seed.exists()

    result = kb_store.publish(db_session, "admin-1", "验证发布后自动导出")

    assert shared.exists() and seed.exists()
    # 两个落点必须逐字节一致（shared 是权威件，仓库种子是可查阅窗口）
    assert shared.read_bytes() == seed.read_bytes()

    raw = json.loads(seed.read_text(encoding="utf-8"))
    assert raw["meta"]["generated"] is True
    assert "请勿手改" in raw["meta"]["note"]
    assert raw["meta"]["kbVersion"] == result["version"]
    assert raw["meta"]["exportedAt"]
    assert raw["version"] == result["version"]

    published = kb_store.load_published(db_session)
    seeded = kb.load_seed_kb(str(seed))
    assert seeded.version == published.version
    assert len(seeded.entries) == len(published.entries) == result["entryCount"]
    assert [entry.id for entry in seeded.entries] == [entry.id for entry in published.entries]
    assert [entry.body for entry in seeded.entries] == [entry.body for entry in published.entries]


def test_export_is_byte_stable_and_matches_published_window(db_session, export_paths, tmp_path) -> None:
    shared, seed = export_paths
    kb_store.ensure_kb_seeded(db_session)
    version = kb_store.publish(db_session, "admin-1")["version"]

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    kb_export.export(db_session, version=version, targets=[first])
    kb_export.export(db_session, version=version, targets=[second])

    assert first.read_bytes() == second.read_bytes()
    # 与发布路径写出的两个落点也完全一致：同一版本不存在"看哪份"的歧义
    assert first.read_bytes() == shared.read_bytes() == seed.read_bytes()


def test_disabled_entry_is_not_exported(db_session, export_paths) -> None:
    shared, seed = export_paths
    kb_store.ensure_kb_seeded(db_session)
    kb_store.update_draft_entry(db_session, "kb-submit-01", {"enabled": False}, "admin-1")
    kb_store.publish(db_session, "admin-1", "停用一条")

    raw = json.loads(shared.read_text(encoding="utf-8"))
    exported_ids = [entry["id"] for entry in raw["entries"]]
    assert "kb-submit-01" not in exported_ids
    assert len(exported_ids) == len(kb_store.load_published(db_session).entries)


def test_publish_failure_writes_no_export(db_session, export_paths) -> None:
    shared, seed = export_paths
    kb_store.ensure_kb_seeded(db_session)
    for row in db_session.execute(select(KbEntryRecord)).scalars():
        kb_store.update_draft_entry(db_session, row.id, {"enabled": False}, "admin-1")

    with pytest.raises(AppError):
        kb_store.publish(db_session, "admin-1", "非法发布")

    assert not shared.exists()
    assert not seed.exists()

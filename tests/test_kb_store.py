"""知识库落库：种子、草稿/发布分离、输入侧硬校验、版本快照与追溯。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.db.models import AiTrace, KbEntryRecord, KbVersion, KbVersionEntry
from app.services import kb_store
from app.services.kb import load_seed_kb


def _entry_payload(**overrides) -> dict:
    base = {
        "title": "测试条目",
        "body": "这是用于测试的知识条目正文。",
        "domains": ["submit"],
        "keywords": ["测试", "条目"],
        "source": "测试用例",
    }
    base.update(overrides)
    return base


def test_seed_is_idempotent_and_keeps_file_version(db_session) -> None:
    seed = load_seed_kb()
    assert kb_store.ensure_kb_seeded(db_session) is True
    assert kb_store.ensure_kb_seeded(db_session) is False

    version = db_session.execute(
        select(KbVersion).where(KbVersion.version == seed.version)
    ).scalars().first()
    assert version is not None
    assert version.entry_count == len(seed.entries)
    assert db_session.query(KbEntryRecord).count() == len(seed.entries)
    assert db_session.query(KbVersionEntry).count() == len(seed.entries)

    published = kb_store.load_published(db_session)
    assert published.version == seed.version
    assert len(published.entries) == len(seed.entries)


def test_edit_draft_does_not_change_published_until_publish(db_session) -> None:
    kb_store.ensure_kb_seeded(db_session)
    before = kb_store.load_published(db_session)
    assert kb_store.is_dirty(db_session) is False

    kb_store.update_draft_entry(
        db_session,
        "kb-submit-01",
        {"body": "交单在用户端「交单中心」完成，可逐单或批量交单，平台收单前可撤回。"},
        "admin-1",
    )
    assert kb_store.is_dirty(db_session) is True
    # 未发布：线上仍是旧正文
    assert kb_store.load_published(db_session).version == before.version

    result = kb_store.publish(db_session, "admin-1", "改撤回口径")
    # 只断言"比发布前新"，不断言日期前缀：版本新旧不能依赖运行当天的日期
    assert kb_store.version_key(result["version"]) > kb_store.version_key(before.version)
    assert kb_store.is_dirty(db_session) is False

    after = kb_store.load_published(db_session)
    assert after.version == result["version"]
    entry = after.get("kb-submit-01")
    assert entry is not None and "收单前可撤回" in entry.body


def test_forbidden_business_terms_are_hard_blocked(db_session) -> None:
    kb_store.ensure_kb_seeded(db_session)
    original = db_session.get(KbEntryRecord, "kb-settle-01")
    assert original is not None
    old_body = original.body

    for bad in (
        "每单佣金 8 元，T+3 到账。",
        "结算周期为周结，平台保证通过。",
        "每个团队每天能做 50 单。",
        "收款二维码见 https://example.com。",
        "交单前可随时撤回。",
        "平台收单前可随时撤回。",
    ):
        with pytest.raises(AppError) as exc:
            kb_store.update_draft_entry(db_session, "kb-settle-01", {"body": bad}, "admin-1")
        assert exc.value.code == 6006
        assert exc.value.data["errors"]

    db_session.expire_all()
    assert db_session.get(KbEntryRecord, "kb-settle-01").body == old_body


def test_disable_then_publish_removes_entry_from_answers(db_session) -> None:
    kb_store.ensure_kb_seeded(db_session)
    kb_store.update_draft_entry(db_session, "kb-submit-01", {"enabled": False}, "admin-1")
    kb_store.publish(db_session, "admin-1", "停用交单中心条目")

    published = kb_store.load_published(db_session)
    assert published.get("kb-submit-01") is None
    # 快照里仍保留该条（含 enabled=false），历史可回看
    snapshot = kb_store.get_version(db_session, published.version)
    row = next(item for item in snapshot["entries"] if item["id"] == "kb-submit-01")
    assert row["enabled"] is False


def test_version_snapshot_is_immutable(db_session) -> None:
    kb_store.ensure_kb_seeded(db_session)
    first = kb_store.publish(db_session, "admin-1", "第一版")
    kb_store.update_draft_entry(db_session, "kb-submit-01", {"title": "交单中心（新）"}, "admin-1")
    second = kb_store.publish(db_session, "admin-1", "第二版")
    assert first["version"] != second["version"]
    assert kb_store.version_key(second["version"]) > kb_store.version_key(first["version"])

    old = kb_store.get_version(db_session, first["version"])
    old_entry = next(item for item in old["entries"] if item["id"] == "kb-submit-01")
    assert old_entry["title"] != "交单中心（新）"

    new = kb_store.get_version(db_session, second["version"])
    new_entry = next(item for item in new["entries"] if item["id"] == "kb-submit-01")
    assert new_entry["title"] == "交单中心（新）"


def test_version_key_orders_by_date_then_global_seq() -> None:
    key = kb_store.version_key
    assert key("kb-2026-12-17.5") < key("kb-2026-12-18.6")
    assert key("kb-2026-12-18.6") < key("kb-2026-12-18.7")
    # 旧实现会产出"新一天 .1 比昨天 .5 小"的版本，按 key 比较仍是递增的
    assert key("kb-2026-12-17.5") < key("kb-2026-12-18.1")
    # 解析不了的版本视为最旧，不会让脏数据排到最前
    assert key("unknown") < key("kb-2026-12-18.1")


def test_publish_version_keeps_growing_across_days(db_session, monkeypatch) -> None:
    """跨天发布序号继续递增（不回拨到 .1），机器时钟回拨也不会产生更小的版本。"""
    kb_store.ensure_kb_seeded(db_session)
    seed = load_seed_kb()
    seed_key = kb_store.version_key(seed.version)
    assert seed_key[0]
    # 基准日期跟着种子版本走：种子每发布一次版本日期就前进，写死日期会让用例随种子失效
    seed_day = date.fromisoformat(seed_key[0])

    clock = {"now": datetime.combine(seed_day + timedelta(days=1), time(10, 0))}
    monkeypatch.setattr(kb_store, "now_cn", lambda: clock["now"])

    first = kb_store.publish(db_session, "admin-1", "第一天第一次")["version"]
    second = kb_store.publish(db_session, "admin-1", "第一天第二次")["version"]
    clock["now"] += timedelta(days=1)
    third = kb_store.publish(db_session, "admin-1", "第二天")["version"]
    clock["now"] -= timedelta(days=30)  # 时钟回拨到更早的日期
    fourth = kb_store.publish(db_session, "admin-1", "时钟回拨")["version"]

    keys = [kb_store.version_key(item) for item in (seed.version, first, second, third, fourth)]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)
    # 序号是全局的：跨天继续接着涨，而不是回到 1
    assert kb_store.version_key(first)[1] == seed_key[1] + 1
    assert kb_store.version_key(third)[1] > kb_store.version_key(second)[1]
    # 时钟回拨：日期取历史最大值，序号继续 +
    assert fourth.rsplit(".", 1)[0] == third.rsplit(".", 1)[0]
    assert fourth.endswith(f".{kb_store.version_key(third)[1] + 1}")


def test_publish_refuses_when_all_entries_disabled(db_session) -> None:
    kb_store.ensure_kb_seeded(db_session)
    for row in db_session.execute(select(KbEntryRecord)).scalars():
        kb_store.update_draft_entry(db_session, row.id, {"enabled": False}, "admin-1")
    with pytest.raises(AppError) as exc:
        kb_store.publish(db_session, "admin-1")
    assert exc.value.code == 6006


def test_trace_records_kb_version(client, db_session) -> None:
    resp = client.post("/api/chat/messages", json={"message": "怎么交单", "campaignId": "t"})
    assert resp.status_code == 200
    db_session.expire_all()
    trace = db_session.execute(select(AiTrace)).scalars().one()
    assert trace.kb_version.startswith("kb-")
    assert trace.kb_version == resp.json()["data"]["kbVersion"]

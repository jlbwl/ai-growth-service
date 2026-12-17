"""inbound_events 重放回填：只还原转化字段、可重跑、不推进游标。"""

from __future__ import annotations

import json

from app.core.clock import now_cn
from app.db.models import InboundEvent, Lead, PullCursor
from scripts.backfill_events import main

PHONE_HASH = "a" * 64


def _seed(db_session) -> Lead:
    now = now_cn()
    lead = Lead(
        id="lead_backfill_1",
        channel="douyin",
        campaign_id="c1",
        phone_hash=PHONE_HASH,
        phone_tail="4400",
        consent_at=now,
        consent_version="2026-12-17",
        consent_text_hash="t" * 64,
        consent_source="h5_form",
        match_status="unmatched",
        lead_status="registered",
        promo_sync_status="synced",
        created_at=now,
    )
    db_session.add(lead)
    db_session.add_all(
        [
            InboundEvent(
                promo_seq=1,
                event_id="ev-1",
                event_type="user.registered",
                occurred_at=now,
                payload={
                    "userId": "u1",
                    "phoneHash": PHONE_HASH,
                    "registeredAt": "2026-12-16 10:00:00",
                },
                received_at=now,
            ),
            InboundEvent(
                promo_seq=2,
                event_id="ev-2",
                event_type="order.first_approved",
                occurred_at=now,
                payload={"userId": "u1", "orderId": "o1", "approvedAt": "2026-12-16 12:00:00"},
                received_at=now,
            ),
        ]
    )
    db_session.commit()
    return lead


def _run(argv: list[str], capsys) -> dict:
    assert main(argv) == 0
    out = capsys.readouterr().out.strip().splitlines()
    return json.loads(out[-1])


def test_dry_run_does_not_persist(db_session, capsys) -> None:
    _seed(db_session)
    result = _run(["--dry-run"], capsys)

    assert result["applied"] is False
    assert result["firstApprovedApplied"] == 1
    assert result["firstApprovedLeadsBefore"] == 0
    assert result["firstApprovedLeadsAfter"] == 1

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_backfill_1")
    assert lead.promo_user_id is None
    assert lead.first_approved_at is None


def test_apply_backfills_in_seq_order_and_is_rerunnable(db_session, capsys) -> None:
    _seed(db_session)

    first = _run(["--apply"], capsys)
    assert first["applied"] is True
    assert first["registeredApplied"] == 1
    assert first["firstApprovedApplied"] == 1
    assert first["firstApprovedLeadsAfter"] == 1

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_backfill_1")
    assert lead.promo_user_id == "u1"
    assert lead.registered_at is not None
    assert lead.first_approved_at is not None
    assert lead.first_approved_at.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-16 12:00:00"

    # 重跑不重复写、不报错
    second = _run(["--apply"], capsys)
    assert second["firstApprovedApplied"] == 0
    assert second["firstApprovedLeadsAfter"] == 1


def test_backfill_does_not_touch_cursor(db_session, capsys) -> None:
    _seed(db_session)
    _run(["--apply"], capsys)
    assert db_session.query(PullCursor).count() == 0


def test_mapping_file_backfills_legacy_event_without_linkage_key(db_session, tmp_path, capsys) -> None:
    """历史首单事件没有 userId：用只读导出的 orderId→phoneHash 映射补齐后回填。"""
    now = now_cn()
    lead = Lead(
        id="lead_legacy_1",
        channel="tieba",
        campaign_id="c2",
        phone_hash="b" * 64,
        phone_tail="1234",
        consent_at=now,
        consent_version="2026-12-17",
        consent_text_hash="t" * 64,
        consent_source="h5_form",
        match_status="unmatched",
        lead_status="unverified",
        promo_sync_status="synced",
        created_at=now,
    )
    db_session.add(lead)
    db_session.add(
        InboundEvent(
            promo_seq=9,
            event_id="ev-9",
            event_type="order.first_approved",
            occurred_at=now,
            payload={"orderId": "o9", "approvedAt": "2026-12-16 13:32:00"},
            received_at=now,
        )
    )
    db_session.commit()

    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"o9": "b" * 64}), encoding="utf-8")

    result = _run(["--apply", "--mapping", str(mapping)], capsys)
    assert result["mappedByFile"] == 1
    assert result["firstApprovedApplied"] == 1

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_legacy_1")
    assert lead.first_approved_at is not None
    assert lead.first_approved_at.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-16 13:32:00"

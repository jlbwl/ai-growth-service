"""事件拉取：游标语义、幂等、未知类型、失败不前移、回填。"""

from __future__ import annotations

from typing import Any, Dict, List

from app.db.models import InboundEvent, Lead, PullCursor
from app.services.events_pull import CURSOR_NAME, pull_once
from app.services.promo_client import PromoError


class FakeEventsClient:
    """按页回放的假 promo。pages 里每项是一页的 events；upperBound 由 self.upper_bound 给。"""

    def __init__(self, pages: List[List[Dict[str, Any]]], upper_bound: int = 0) -> None:
        self.pages = pages
        self.upper_bound = upper_bound
        self.calls: List[Dict[str, Any]] = []
        self.error: PromoError | None = None

    def fetch_events(self, cursor: int = 0, limit: int = 100, upper_bound: int = 0,
                     types: str | None = None) -> Dict[str, Any]:
        self.calls.append({"cursor": cursor, "limit": limit, "upperBound": upper_bound})
        if self.error is not None:
            raise self.error
        index = len(self.calls) - 1
        page = self.pages[index] if index < len(self.pages) else []
        has_more = index + 1 < len(self.pages)
        next_cursor = int(page[-1]["seq"]) if page else cursor
        return {
            "events": page,
            "nextCursor": str(next_cursor),
            "hasMore": has_more,
            "upperBound": str(self.upper_bound or (page[-1]["seq"] if page else cursor)),
        }


def _event(
    seq: int, etype: str, payload: Dict[str, Any], occurred: str = "2026-12-16 10:00:00"
) -> Dict[str, Any]:
    return {
        "eventId": f"ev-{seq}",
        "seq": str(seq),
        "type": etype,
        "version": 1,
        "occurredAt": occurred,
        "payload": payload,
    }


def _lead(db_session, **kwargs) -> Lead:
    from app.core.clock import now_cn

    now = now_cn()
    base = {
        "id": kwargs.pop("id", "lead_x"),
        "channel": "douyin",
        "campaign_id": "c1",
        "phone_hash": "h" * 64,
        "phone_tail": "0001",
        "consent_at": now,
        "consent_version": "v1",
        "consent_text_hash": "t" * 64,
        "consent_source": "h5_form",
        "created_at": now,
        "match_status": "unmatched",
        "lead_status": "unverified",
        "promo_sync_status": "synced",
    }
    base.update(kwargs)
    lead = Lead(**base)
    db_session.add(lead)
    db_session.commit()
    return lead


def test_normal_advance(db_session) -> None:
    client = FakeEventsClient(
        [[_event(1, "user.registered", {"userId": "u1"}), _event(2, "order.first_approved", {})]]
    )
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    assert report.error == ""
    assert report.stored == 2
    row = db_session.get(PullCursor, CURSOR_NAME)
    assert row is not None
    assert row.cursor == 2
    assert row.upper_bound == 0  # 追平后重置，下一轮重新取快照
    assert db_session.query(InboundEvent).count() == 2


def test_upper_bound_is_reused_within_round(db_session) -> None:
    client = FakeEventsClient(
        [
            [_event(1, "user.registered", {"userId": "u1"})],
            [_event(2, "user.registered", {"userId": "u2"})],
        ],
        upper_bound=5,
    )
    pull_once(db_session, client)  # type: ignore[arg-type]

    # 首轮不带 upperBound，第二轮必须原样回传同一上界
    assert client.calls[0]["upperBound"] == 0
    assert client.calls[1]["upperBound"] == 5
    row = db_session.get(PullCursor, CURSOR_NAME)
    assert row is not None and row.cursor == 2


def test_has_more_loops_until_done(db_session) -> None:
    pages = [[_event(i, "user.registered", {"userId": f"u{i}"})] for i in range(1, 4)]
    client = FakeEventsClient(pages, upper_bound=3)
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    assert report.rounds == 3
    assert report.stored == 3
    assert db_session.query(InboundEvent).count() == 3


def test_unknown_type_skipped_but_cursor_advances(db_session) -> None:
    client = FakeEventsClient([[_event(7, "user.merged", {"userId": "u9"})]])
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    assert report.unknown_types == 1
    assert report.stored == 1  # 原始事件仍落库，便于后续补映射
    row = db_session.get(PullCursor, CURSOR_NAME)
    assert row is not None and row.cursor == 7


def test_user_deleted_revokes_and_clears_pii(db_session) -> None:
    """注销事件必须被消费：墓碑 + 清 PII + 审计，而不是只打一行日志。"""
    lead = _lead(db_session, phone_hash="d" * 64, promo_user_id="u9", consent_ip="1.2.3.4")
    client = FakeEventsClient([[_event(8, "user.deleted", {"userId": "u9"})]])
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    db_session.refresh(lead)
    assert report.deleted == 1
    assert report.unknown_types == 0
    assert lead.consent_revoked_at is not None
    assert lead.lead_status == "revoked"
    assert lead.phone_hash is None
    assert lead.consent_ip == ""


def test_replay_is_idempotent(db_session) -> None:
    events = [_event(1, "user.registered", {"userId": "u1", "phoneHash": "h" * 64})]
    lead = _lead(db_session, phone_hash="h" * 64)

    pull_once(db_session, FakeEventsClient([events]))  # type: ignore[arg-type]
    second = pull_once(db_session, FakeEventsClient([events]))  # type: ignore[arg-type]

    assert second.duplicates == 1
    assert db_session.query(InboundEvent).count() == 1
    db_session.refresh(lead)
    assert lead.registered_at is not None


def test_failure_does_not_advance_cursor(db_session) -> None:
    client = FakeEventsClient([[_event(1, "user.registered", {})]])
    client.error = PromoError("timeout", status_code=0, code=0, retryable=True)

    report = pull_once(db_session, client)  # type: ignore[arg-type]

    assert report.error
    row = db_session.get(PullCursor, CURSOR_NAME)
    assert row is not None and row.cursor == 0
    assert db_session.query(InboundEvent).count() == 0


def test_registered_event_backfills_by_phone_hash(db_session) -> None:
    lead = _lead(db_session, phone_hash="a" * 64)
    client = FakeEventsClient(
        [
            [
                _event(
                    3,
                    "user.registered",
                    {"userId": "u42", "phoneHash": "a" * 64, "registeredAt": "2026-12-16 11:22:33"},
                )
            ]
        ]
    )
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    db_session.refresh(lead)
    assert report.registered == 1
    assert lead.registered_at is not None
    assert lead.registered_at.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-16 11:22:33"
    assert lead.promo_user_id == "u42"


def test_event_without_linkage_key_is_stored_but_unmatched(db_session) -> None:
    """promo 当前 payload 没有 phoneHash/userId 时：事件照存，回填留待重放。"""
    _lead(db_session, phone_hash="b" * 64)
    client = FakeEventsClient([[_event(4, "order.first_approved", {"orderId": "o1"})]])
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    assert report.unmatched == 1
    assert report.stored == 1
    assert db_session.query(InboundEvent).count() == 1


def test_first_approved_backfills_when_user_id_present(db_session) -> None:
    lead = _lead(db_session, phone_hash="c" * 64, promo_user_id="u77")
    client = FakeEventsClient(
        [[_event(5, "order.first_approved", {"userId": "u77", "approvedAt": "2026-12-16 12:00:00"})]]
    )
    report = pull_once(db_session, client)  # type: ignore[arg-type]

    db_session.refresh(lead)
    assert report.first_approved == 1
    assert lead.first_approved_at is not None

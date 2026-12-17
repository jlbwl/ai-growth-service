"""线索跟进闭环：0→1 流转、终态不覆盖、日志倒序、撤回拒绝跟进。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from urllib.parse import urlencode

from app.core.clock import now_cn
from app.db.models import Lead, LeadFollowLog
from tests.conftest import sign_internal


def _lead(db_session, **kwargs) -> Lead:
    now = now_cn()
    lead_id = str(kwargs.get("id") or "lead_follow_1")
    base = {
        "id": lead_id,
        "channel": "douyin",
        "campaign_id": "c1",
        # 同一 (channel, campaign_id) 下 phone_hash 唯一，测试里按 id 派生
        "phone_hash": hashlib.sha256(lead_id.encode()).hexdigest(),
        "phone_tail": "4400",
        "consent_at": now,
        "consent_version": "2026-12-17",
        "consent_text_hash": "t" * 64,
        "consent_source": "h5_form",
        "match_status": "unmatched",
        "lead_status": "verified",
        "promo_sync_status": "synced",
        "created_at": now,
    }
    base.update(kwargs)
    lead = Lead(**base)
    db_session.add(lead)
    db_session.commit()
    return lead


def _request(client, method: str, path: str, payload: dict | None = None, query: str = ""):
    body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    headers = sign_internal(method, path, query=query, body=body)
    url = f"{path}?{query}" if query else path
    if method == "GET":
        return client.get(url, headers=headers)
    if method == "PUT":
        return client.put(url, content=body, headers=headers)
    return client.post(url, content=body, headers=headers)


def test_requires_internal_signature(client, db_session) -> None:
    _lead(db_session)
    resp = client.get("/internal/v1/leads/lead_follow_1/follow-logs")
    assert resp.status_code == 401
    assert resp.json()["code"] == 6001


def test_first_follow_moves_pending_to_following(client, db_session) -> None:
    lead = _lead(db_session, follow_status=0, last_follow_time=None)

    resp = _request(
        client,
        "POST",
        f"/internal/v1/leads/{lead.id}/follow",
        {
            "followType": "电话",
            "content": "已电话沟通，客户想了解结算周期",
            "nextFollowTime": "2026-12-20 10:30:00",
            "operator": "admin-1",
        },
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["followStatus"] == 1
    assert data["lastFollowTime"]
    assert data["log"]["followType"] == "电话"
    assert data["log"]["nextFollowTime"] == "2026-12-20 10:30:00"

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_follow_1")
    assert lead.follow_status == 1
    assert lead.last_follow_time is not None
    log = db_session.query(LeadFollowLog).filter_by(lead_id=lead.id).one()
    assert log.content == "已电话沟通，客户想了解结算周期"
    assert log.created_by == "admin-1"


def test_converted_and_lost_status_not_overwritten(client, db_session) -> None:
    _lead(db_session, id="lead_converted", follow_status=2)
    _lead(db_session, id="lead_lost", follow_status=3)

    converted = _request(
        client,
        "POST",
        "/internal/v1/leads/lead_converted/follow",
        {"followType": "微信", "content": "再次确认合作意向"},
    )
    lost = _request(
        client,
        "POST",
        "/internal/v1/leads/lead_lost/follow",
        {"followType": "其他", "content": "最后一次回访"},
    )

    assert converted.status_code == 200 and converted.json()["data"]["followStatus"] == 2
    assert lost.status_code == 200 and lost.json()["data"]["followStatus"] == 3
    db_session.expire_all()
    assert db_session.get(Lead, "lead_converted").follow_status == 2
    assert db_session.get(Lead, "lead_lost").follow_status == 3


def test_follow_logs_are_desc_by_time(client, db_session) -> None:
    lead = _lead(db_session)
    db_session.add_all(
        [
            LeadFollowLog(
                id="fwl_old",
                lead_id=lead.id,
                follow_type="电话",
                content="第一次",
                created_by="admin-1",
                created_at=datetime(2026, 12, 15, 9, 0, 0),
            ),
            LeadFollowLog(
                id="fwl_new",
                lead_id=lead.id,
                follow_type="微信",
                content="第二次",
                created_by="admin-2",
                created_at=datetime(2026, 12, 17, 15, 0, 0),
            ),
        ]
    )
    db_session.commit()

    resp = _request(client, "GET", f"/internal/v1/leads/{lead.id}/follow-logs")

    assert resp.status_code == 200, resp.text
    logs = resp.json()["data"]["logs"]
    assert [item["id"] for item in logs] == ["fwl_new", "fwl_old"]
    # 响应不含手机号明文 / 哈希
    serialized = json.dumps(resp.json(), ensure_ascii=False)
    for forbidden in ["13800004400", "phoneHash", "phone_hash", "phoneTail", "phone_tail"]:
        assert forbidden not in serialized


def test_revoked_lead_rejects_follow_and_status_change(client, db_session) -> None:
    lead = _lead(
        db_session,
        id="lead_revoked",
        lead_status="revoked",
        consent_revoked_at=now_cn(),
    )

    follow = _request(
        client,
        "POST",
        f"/internal/v1/leads/{lead.id}/follow",
        {"followType": "电话", "content": "不应写入"},
    )
    status = _request(
        client,
        "PUT",
        f"/internal/v1/leads/{lead.id}/status",
        {"followStatus": 2},
    )

    assert follow.status_code == 400
    assert follow.json()["code"] == 6410
    assert status.status_code == 400
    assert status.json()["code"] == 6410
    assert db_session.query(LeadFollowLog).count() == 0
    db_session.expire_all()
    assert db_session.get(Lead, "lead_revoked").follow_status == 0


def test_manual_status_update(client, db_session) -> None:
    lead = _lead(db_session)

    resp = _request(
        client,
        "PUT",
        f"/internal/v1/leads/{lead.id}/status",
        {"followStatus": 2},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["followStatus"] == 2
    db_session.expire_all()
    assert db_session.get(Lead, lead.id).follow_status == 2

    invalid = _request(
        client,
        "PUT",
        f"/internal/v1/leads/{lead.id}/status",
        {"followStatus": 9},
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == 6006


def test_invalid_follow_payload(client, db_session) -> None:
    lead = _lead(db_session)

    bad_type = _request(
        client,
        "POST",
        f"/internal/v1/leads/{lead.id}/follow",
        {"followType": "短信", "content": "x"},
    )
    empty = _request(
        client,
        "POST",
        f"/internal/v1/leads/{lead.id}/follow",
        {"followType": "电话", "content": "  "},
    )

    assert bad_type.status_code == 400 and bad_type.json()["code"] == 6006
    assert empty.status_code == 400 and empty.json()["code"] == 6006
    assert db_session.query(LeadFollowLog).count() == 0


def test_follow_states_batch_and_status_filter(client, db_session) -> None:
    _lead(db_session, id="lead_a", follow_status=1, created_at=datetime(2026, 12, 16, 10, 0, 0))
    _lead(db_session, id="lead_b", follow_status=1, created_at=datetime(2026, 12, 15, 10, 0, 0))
    _lead(db_session, id="lead_c", follow_status=0, created_at=datetime(2026, 12, 14, 10, 0, 0))

    states = _request(
        client,
        "POST",
        "/internal/v1/leads/follow-states",
        {"leadIds": ["lead_a", "lead_b", "lead_c", "lead_missing"]},
    )
    assert states.status_code == 200, states.text
    by_id = {item["leadId"]: item for item in states.json()["data"]["items"]}
    assert by_id["lead_a"]["followStatus"] == 1
    assert by_id["lead_c"]["followStatus"] == 0
    assert "lead_missing" not in by_id

    query = urlencode(
        {
            "from": "2026-12-14",
            "to": "2026-12-16",
            "followStatus": 1,
            "channel": "",
            "page": 1,
            "pageSize": 20,
        }
    )
    filtered = _request(client, "GET", "/internal/v1/leads/follow-ids", query=query)
    assert filtered.status_code == 200, filtered.text
    data = filtered.json()["data"]
    assert data["total"] == 2
    assert [item["leadId"] for item in data["items"]] == ["lead_a", "lead_b"]

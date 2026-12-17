"""撤回/删除通道：先标记、后清理、留审计；重复调用幂等；清理失败不半删。"""

from __future__ import annotations

import json

from app.core.clock import now_cn
from app.db.models import Conversation, Lead, LeadRevocation, Message
from tests.conftest import sign_internal

PATH = "/internal/v1/leads/revoke"


def _lead(db_session, **kwargs) -> Lead:
    now = now_cn()
    base = {
        "id": "lead_revoke_1",
        "channel": "douyin",
        "campaign_id": "c1",
        "phone_hash": "a" * 64,
        "phone_tail": "4400",
        "consent_at": now,
        "consent_version": "2026-12-17",
        "consent_text_hash": "t" * 64,
        "consent_source": "h5_form",
        "consent_ip": "203.0.113.9",
        "consent_user_agent": "Mozilla/5.0",
        "promo_user_id": "u1",
        "match_status": "unmatched",
        "lead_status": "registered",
        "promo_sync_status": "synced",
        "created_at": now,
    }
    base.update(kwargs)
    lead = Lead(**base)
    db_session.add(lead)
    db_session.commit()
    return lead


def _post(client, payload: dict, **sign_kwargs):
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = sign_internal("POST", PATH, body=body, **sign_kwargs)
    return client.post(PATH, content=body, headers=headers)


def test_requires_internal_signature(client, db_session) -> None:
    _lead(db_session)
    resp = client.post(PATH, json={"leadId": "lead_revoke_1"})
    assert resp.status_code == 401
    assert resp.json()["code"] == 6001


def test_revoke_marks_then_clears_and_audits(client, db_session) -> None:
    lead = _lead(db_session)
    conv = Conversation(
        id="conv_1",
        channel="web",
        campaign_id="c1",
        client_ip_hash="x" * 32,
        created_at=now_cn(),
        updated_at=now_cn(),
        lead_id=lead.id,
    )
    msg = Message(
        id="msg_1",
        conversation_id=conv.id,
        channel="web",
        direction="inbound",
        provider_msg_id="p1",
        content="我的号码 138****4400",
        phone_e164="13800004400",
        occurred_at=now_cn(),
        created_at=now_cn(),
    )
    db_session.add_all([conv, msg])
    db_session.commit()

    resp = _post(
        client,
        {
            "leadId": lead.id,
            "phoneHash": "a" * 64,
            "source": "promo_admin",
            "operator": "admin-42",
            "reason": "用户要求删除",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["revoked"] is True
    assert data["alreadyRevoked"] is False
    assert data["piiCleared"] is True
    assert data["auditId"]

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_revoke_1")
    assert lead is not None
    # 墓碑（保留骨架行）与 PII 清理
    assert lead.consent_revoked_at is not None
    assert lead.lead_status == "revoked"
    assert lead.phone_hash is None
    assert lead.promo_user_id is None
    assert lead.phone_tail == ""
    assert lead.consent_ip == ""
    assert lead.consent_user_agent == ""
    # 同意凭证保留（举证需要），只清可识别个人的列
    assert lead.consent_version == "2026-12-17"

    db_session.expire_all()
    assert db_session.get(Message, "msg_1").phone_e164 is None

    audit = db_session.query(LeadRevocation).filter_by(lead_id="lead_revoke_1").one()
    assert audit.source == "promo_admin"
    assert audit.operator == "admin-42"
    assert audit.status == "cleared"
    assert audit.marked_at is not None
    assert audit.pii_cleared_at is not None
    assert "phone_hash" in (audit.cleared_fields or [])
    assert "messages.phone_e164" in (audit.cleared_fields or [])


def test_revoke_is_idempotent(client, db_session) -> None:
    _lead(db_session)
    payload = {"leadId": "lead_revoke_1", "source": "promo_admin", "operator": "admin-42"}

    first = _post(client, payload)
    second = _post(client, payload)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["data"]["alreadyRevoked"] is False
    assert second.json()["data"]["alreadyRevoked"] is True
    assert second.json()["data"]["clearedFields"] == []

    audits = db_session.query(LeadRevocation).filter_by(lead_id="lead_revoke_1").all()
    assert len(audits) == 2
    assert all(item.status == "cleared" for item in audits)


def test_not_found_returns_6404(client, db_session) -> None:
    resp = _post(client, {"leadId": "lead_missing", "source": "promo_admin"})
    assert resp.status_code == 404
    assert resp.json()["code"] == 6404


def test_invalid_source_is_rejected(client, db_session) -> None:
    _lead(db_session)
    resp = _post(client, {"leadId": "lead_revoke_1", "source": "whatever"})
    assert resp.status_code == 400
    assert resp.json()["code"] == 6006


def test_cleanup_failure_keeps_tombstone_and_can_retry(client, db_session, monkeypatch) -> None:
    from app.services import revocation

    _lead(db_session)

    def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(revocation, "_clear_pii", boom)

    failed = _post(client, {"leadId": "lead_revoke_1", "source": "promo_admin"})
    assert failed.status_code == 500

    db_session.expire_all()
    lead = db_session.get(Lead, "lead_revoke_1")
    # 墓碑先落盘：清理失败也不会退回"可联系"状态
    assert lead.consent_revoked_at is not None
    assert lead.lead_status == "revoked"
    assert lead.phone_hash == "a" * 64  # 清理整体回滚，不留半删

    audit = db_session.query(LeadRevocation).filter_by(lead_id="lead_revoke_1").one()
    assert audit.status == "cleanup_failed"
    assert audit.pii_cleared_at is None
    assert audit.error == "RuntimeError"

    # 恢复后重试：补做清理，幂等命中
    monkeypatch.undo()
    retried = _post(client, {"leadId": "lead_revoke_1", "source": "internal"})
    assert retried.status_code == 200
    assert retried.json()["data"]["alreadyRevoked"] is True

    db_session.expire_all()
    assert db_session.get(Lead, "lead_revoke_1").phone_hash is None

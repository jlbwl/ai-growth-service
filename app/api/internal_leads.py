"""线索撤回/删除内部接口（promo 管理端 → growth）。

入口在 promo 管理端「AI 获客线索」明细页：管理员填写原因后，promo 先调用这里，
growth 完成「墓碑 → 清理 PII → 审计」后返回；随后 promo 再清自己的 lead_source。

鉴权与 `/internal/v1/kb/*` 完全一致（HMAC + 回环守卫）；公网不可达。
幂等：同一 leadId 重复撤回返回 `alreadyRevoked=true`，并会补做未完成的清理。
"""

from __future__ import annotations

import re
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, envelope
from app.core.internal_auth import require_internal_auth
from app.db.models import Lead
from app.db.session import get_db
from app.services.revocation import SOURCES, revoke_lead

router = APIRouter(tags=["internal-leads"], prefix="/internal/v1/leads")

_LEAD_ID_MAX = 64
_PHONE_HASH = re.compile(r"^[a-f0-9]{64}$")


async def _json_body(request: Request) -> Dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError:
        raise AppError("请求体不是合法 JSON", 6006, 400) from None
    if not isinstance(payload, dict):
        raise AppError("请求体必须是 JSON 对象", 6006, 400)
    return payload


def _resolve_lead(session: Session, lead_id: str, phone_hash: str) -> Lead:
    lead = session.get(Lead, lead_id)
    if lead is None and phone_hash:
        # leadId 对不上的兜底：按 phoneHash 找最早一条（同号跨渠道时以首条为墓碑）
        stmt = (
            select(Lead)
            .where(Lead.phone_hash == phone_hash)
            .order_by(Lead.created_at.asc())
            .limit(1)
        )
        lead = session.execute(stmt).scalars().first()
    if lead is None:
        raise AppError("线索不存在", 6404, 404)
    return lead


@router.post("/revoke")
async def revoke(
    request: Request,
    key_id: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    payload = await _json_body(request)

    lead_id = str(payload.get("leadId") or "").strip()
    if not lead_id or len(lead_id) > _LEAD_ID_MAX:
        raise AppError("leadId 参数不合法", 6006, 400)

    phone_hash = str(payload.get("phoneHash") or "").strip().lower()
    if phone_hash and not _PHONE_HASH.match(phone_hash):
        raise AppError("phoneHash 格式非法", 6006, 400)

    source = str(payload.get("source") or "internal")
    if source not in SOURCES:
        raise AppError("source 非法", 6006, 400)

    operator = str(payload.get("operator") or key_id)[:64]
    reason = str(payload.get("reason") or "")[:255]

    lead = _resolve_lead(db, lead_id, phone_hash)
    result = revoke_lead(db, lead, source=source, operator=operator, reason=reason)
    return JSONResponse(envelope(0, "ok", result))

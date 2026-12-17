"""线索撤回/删除与跟进闭环内部接口（promo 管理端 → growth）。

入口在 promo 管理端「AI 获客线索」明细页：
- 撤回/删除：管理员填写原因后，promo 先调用 `/revoke`，growth 完成
  「墓碑 → 清理 PII → 审计」后返回；随后 promo 再清自己的 lead_source。
- 跟进：promo 管理端通过 `/follow-logs`、`/follow`、`/status` 读写跟进状态与记录，
  growth 是唯一事实源；撤回过的线索一律拒绝跟进（6410）。

鉴权与 `/internal/v1/kb/*` 完全一致（HMAC + 回环守卫）；公网不可达。
分页列表需要的批量状态读取走 `/follow-states` 与 `/follow-ids`，响应里不含手机号。
"""

from __future__ import annotations

import re
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, envelope
from app.core.internal_auth import require_internal_auth
from app.db.models import Lead
from app.db.session import get_db
from app.services import lead_follow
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


def _lead_id(raw: Any) -> str:
    lead_id = str(raw or "").strip()
    if not lead_id or len(lead_id) > _LEAD_ID_MAX:
        raise AppError("leadId 参数不合法", 6006, 400)
    return lead_id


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

    lead_id = _lead_id(payload.get("leadId"))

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


@router.get("/{lead_id}/follow-logs")
def follow_logs(
    lead_id: str,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """按时间倒序返回跟进记录；已撤回线索仍可回看历史，但不能再新增跟进。"""
    lead = lead_follow.get_lead(db, _lead_id(lead_id))
    return JSONResponse(envelope(0, "ok", lead_follow.list_follow_logs(db, lead)))


@router.post("/{lead_id}/follow")
async def add_follow(
    lead_id: str,
    request: Request,
    key_id: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """提交一条跟进：写记录 + 更新 lastFollowTime；待跟进自动流转为跟进中。"""
    payload = await _json_body(request)
    lead = lead_follow.get_lead(db, _lead_id(lead_id))

    result = lead_follow.add_follow(
        db,
        lead,
        follow_type=str(payload.get("followType") or ""),
        content=str(payload.get("content") or ""),
        next_follow_time=lead_follow.parse_datetime(payload.get("nextFollowTime")),
        operator=str(payload.get("operator") or key_id),
    )
    return JSONResponse(envelope(0, "ok", result))


@router.put("/{lead_id}/status")
async def update_status(
    lead_id: str,
    request: Request,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """人工修改跟进状态（含标记已转化 / 已流失）。"""
    payload = await _json_body(request)
    lead = lead_follow.get_lead(db, _lead_id(lead_id))

    raw = payload.get("followStatus")
    try:
        status = int(str(raw))
    except (TypeError, ValueError):
        raise AppError("跟进状态不合法", 6006, 400) from None

    return JSONResponse(envelope(0, "ok", lead_follow.update_follow_status(db, lead, status)))


@router.post("/follow-states")
async def follow_states(
    request: Request,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """批量读取跟进状态（promo 列表按当前页 leadId 回填，避免逐条调用）。"""
    payload = await _json_body(request)
    raw_ids = payload.get("leadIds")
    if not isinstance(raw_ids, list):
        raise AppError("leadIds 必须是数组", 6006, 400)
    if len(raw_ids) > lead_follow.LEAD_IDS_MAX:
        raise AppError(f"leadIds 最多 {lead_follow.LEAD_IDS_MAX} 个", 6006, 400)

    items = lead_follow.list_states(db, [str(item) for item in raw_ids])
    return JSONResponse(envelope(0, "ok", {"items": items}))


@router.get("/follow-ids")
def follow_ids(
    created_from: str = Query(alias="from"),
    created_to: str = Query(alias="to"),
    follow_status: int = Query(alias="followStatus", default=0),
    channel: str = "",
    page: int = 1,
    page_size: int = Query(alias="pageSize", default=20),
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """按跟进状态筛选线索 ID（promo 列表筛选用；保证总数与分页正确）。"""
    data = lead_follow.list_lead_ids_by_follow_status(
        db,
        created_from=created_from,
        created_to=created_to,
        follow_status=follow_status,
        channel=(channel or "").strip(),
        page=page,
        page_size=page_size,
    )
    return JSONResponse(envelope(0, "ok", data))


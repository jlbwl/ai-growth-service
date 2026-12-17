"""知识库内部接口（promo → growth）：列表 / 编辑 / 启停 / 发布 / 版本快照。

调用方是 promo 管理端（经 promo API 转发），所有请求都走 HMAC 入站鉴权 +
回环守卫；growth 不暴露任何直连数据库的能力。

为什么发布单独一个动作：
- 编辑只改草稿，不影响线上；`POST /publish` 才生成不可变版本快照并让答疑立即切换；
- 版本号 `kb-YYYY-MM-DD.N` 由服务端生成，调用方不能指定，避免跳号/覆盖历史。
"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.errors import AppError, envelope
from app.core.internal_auth import require_internal_auth
from app.db.session import get_db
from app.services import kb_store

router = APIRouter(tags=["internal-kb"], prefix="/internal/v1/kb")


async def _json_body(request: Request) -> Dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError:
        raise AppError("请求体不是合法 JSON", 6006, 400) from None
    if not isinstance(payload, dict):
        raise AppError("请求体必须是 JSON 对象", 6006, 400)
    return payload


@router.get("/entries")
def list_entries(
    _key: str = Depends(require_internal_auth), db: Session = Depends(get_db)
) -> JSONResponse:
    data = {
        "entries": kb_store.list_draft_entries(db),
        "published": kb_store.latest_published_meta(db),
        "dirty": kb_store.is_dirty(db),
    }
    return JSONResponse(envelope(0, "ok", data))


@router.put("/entries/{entry_id}")
async def update_entry(
    entry_id: str,
    request: Request,
    key_id: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    payload = await _json_body(request)
    payload.setdefault("operator", key_id)
    operator = str(payload.pop("operator") or key_id)
    editable = ("title", "body", "domains", "keywords", "source", "enabled")
    patch = {field: payload[field] for field in editable if field in payload}
    entry = kb_store.update_draft_entry(db, entry_id, patch, operator)
    return JSONResponse(envelope(0, "ok", entry))


@router.post("/publish")
async def publish(
    request: Request,
    key_id: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    payload = await _json_body(request)
    operator = str(payload.get("operator") or key_id)
    note = str(payload.get("note") or "")
    result = kb_store.publish(db, operator, note)
    return JSONResponse(envelope(0, "ok", result))


@router.get("/versions")
def list_versions(
    limit: int = 20,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    return JSONResponse(envelope(0, "ok", {"versions": kb_store.list_versions(db, limit)}))


@router.get("/versions/{version}")
def get_version(
    version: str,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    return JSONResponse(envelope(0, "ok", kb_store.get_version(db, version)))

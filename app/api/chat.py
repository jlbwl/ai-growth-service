"""站内 AI 答疑 API（与落地页同域，不跳第三方）。

一个入口：`POST /api/chat/messages`。
- 首次不带 conversationId 时服务端生成并返回，前端存在 localStorage；
- 响应里带 traceId / kbIds / handoff / mode，前端据此展示"转人工"，运营据此追溯；
- 被限流时返回 429 + Retry-After（不用全局信封兜底，否则丢头）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.errors import RateLimited, envelope
from app.db.session import get_db
from app.services.ai_chat import answer_question
from app.services.llm_client import ChatModel, get_chat_model

router = APIRouter(tags=["ai-chat"])


def client_ip(request: Request) -> str:
    """反代后取真实来源 IP：Nginx 已把 $remote_addr 写进 X-Real-IP。"""
    forwarded = (request.headers.get("x-real-ip") or "").strip()
    if forwarded:
        return forwarded
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client else ""


@router.post("/api/chat/messages")
def post_message(
    request: Request,
    payload: dict,
    db: Session = Depends(get_db),
    model: ChatModel = Depends(get_chat_model),
) -> JSONResponse:
    try:
        result = answer_question(
            db,
            question=str(payload.get("message") or ""),
            conversation_id=str(payload.get("conversationId") or ""),
            campaign_id=str(payload.get("campaignId") or ""),
            client_ip=client_ip(request),
            model=model,
        )
    except RateLimited as exc:
        response = JSONResponse(
            envelope(6429, exc.message, {"retryAfter": exc.retry_after}), status_code=429
        )
        response.headers["Retry-After"] = str(exc.retry_after)
        return response

    return JSONResponse(
        envelope(
            0,
            "ok",
            {
                "conversationId": result.conversation_id,
                "traceId": result.trace_id,
                "reply": result.reply,
                "kbIds": result.kb_ids,
                "handoff": result.handoff,
                "mode": result.mode,
                "kbVersion": result.kb_version,
                "latencyMs": result.latency_ms,
            },
        )
    )

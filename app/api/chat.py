"""站内 AI 答疑 API（与落地页同域，不跳第三方）。

一个入口：`POST /api/chat/messages`。
- 首次不带 conversationId 时服务端生成并返回，前端存在 localStorage；
- 响应里带 traceId / kbIds / handoff / mode，前端据此展示"转人工"，运营据此追溯；
- 被限流时返回 429 + Retry-After（不用全局信封兜底，否则丢头）。
"""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from typing import Iterator, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.wecom import get_kf_client
from app.core.errors import AppError, FeatureDisabledError, RateLimited, envelope
from app.core.internal_auth import require_internal_auth
from app.core.logging import get_logger
from app.db.models import Conversation
from app.db.session import get_db, get_session_factory
from app.services.ai_chat import answer_question, ip_hash, new_id
from app.services.conversation_state import reset_conversation_to_ai
from app.services.llm_client import ChatModel, get_chat_model

logger = get_logger(__name__)

router = APIRouter(tags=["ai-chat"])

# 站内"游客稳定标识"：前端 localStorage 生成，只用于身份绑定的渠道用户维度。
# 不做账号体系，也不参与会话归属（会话仍按 client_ip_hash 校验）。
_VISITOR_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def visitor_id(payload: dict) -> str:
    value = str(payload.get("visitorId") or "").strip()
    return value if _VISITOR_ID.match(value) else ""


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
            channel_user_id=visitor_id(payload),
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


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    # Nginx 默认会缓冲响应；这个头让它对 SSE 直通，否则前端要等整段结束才收到。
    "X-Accel-Buffering": "no",
}


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


@router.post("/api/chat/messages/stream")
def post_message_stream(
    request: Request,
    payload: dict,
    model: ChatModel = Depends(get_chat_model),
) -> StreamingResponse:
    """h5 专用 SSE 版本：首字一到就推给前端；企微客服仍走上面的 JSON 接口一次性发送。

    编排、四层防线、落库与限流全部复用 `answer_question`，这里只换传输层：
    - 用独立线程跑同步编排，事件通过队列交给 StreamingResponse；
    - `done` 事件里的 reply 是**校验后的最终答案**，前端以它为准做最后校正。
    """
    question = str(payload.get("message") or "")
    conversation_id = str(payload.get("conversationId") or "")
    campaign_id = str(payload.get("campaignId") or "")
    visitor = visitor_id(payload)
    ip = client_ip(request)
    started = time.monotonic()

    def worker(events: queue.Queue[Optional[tuple[str, dict]]]) -> None:
        db = get_session_factory()()
        try:
            result = answer_question(
                db,
                question=question,
                conversation_id=conversation_id,
                campaign_id=campaign_id,
                client_ip=ip,
                model=model,
                channel_user_id=visitor,
                on_delta=lambda text: events.put(("delta", {"text": text})),
            )
            events.put(
                (
                    "done",
                    {
                        "conversationId": result.conversation_id,
                        "traceId": result.trace_id,
                        "reply": result.reply,
                        "kbIds": result.kb_ids,
                        "handoff": result.handoff,
                        "mode": result.mode,
                        "kbVersion": result.kb_version,
                        "latencyMs": result.latency_ms,
                        "firstTokenMs": result.first_token_ms or result.latency_ms,
                        "serverMs": int((time.monotonic() - started) * 1000),
                    },
                )
            )
        except RateLimited as exc:
            events.put(
                (
                    "error",
                    {"code": 6429, "message": exc.message, "retryAfter": exc.retry_after},
                )
            )
        except AppError as exc:
            events.put(("error", {"code": exc.code, "message": exc.message, "data": exc.data}))
        except Exception:  # noqa: BLE001 - 流式连接已经 200，只能以 error 事件告知
            logger.exception("[ai] stream worker failed")
            events.put(("error", {"code": 6500, "message": "服务器内部错误"}))
        finally:
            db.close()
            events.put(None)

    def event_stream() -> Iterator[bytes]:
        events: queue.Queue[Optional[tuple[str, dict]]] = queue.Queue()
        threading.Thread(target=worker, args=(events,), daemon=True).start()
        while True:
            item = events.get()
            if item is None:
                break
            event, data = item
            yield _sse(event, data)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


def _close_local(db: Session, conv: Conversation, reason: str) -> None:
    reset_conversation_to_ai(db, conv, None, reason=reason)


@router.post("/api/chat/close")
def close_chat(request: Request, payload: dict, db: Session = Depends(get_db)) -> JSONResponse:
    """落地页「结束咨询」：清空当前会话上下文并回到 AI 初态。

    鉴权：站内没有账号体系，用"会话归属"兜底——会话上存的是来源 IP 的不可逆摘要，
    与本次请求的来源 IP 对不上就 403，不能拿别人的 conversationId 清别人的会话。
    不存在的会话按幂等处理（直接给一个新的 conversationId），不暴露"该 id 是否存在"。
    """
    conv_id = str(payload.get("conversationId") or "").strip()
    conv = db.get(Conversation, conv_id) if conv_id else None
    if conv is not None:
        if conv.client_ip_hash and conv.client_ip_hash != ip_hash(client_ip(request)):
            return JSONResponse(envelope(6403, "无权操作该会话", {}), status_code=403)
        _close_local(db, conv, "web_close_button")
    return JSONResponse(
        envelope(0, "ok", {"closed": True, "conversationId": new_id("conv")})
    )


@router.post("/internal/v1/conversations/{conv_id}/close")
def internal_close_conversation(
    conv_id: str,
    _key: str = Depends(require_internal_auth),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """管理端/内部调用：结束会话（企微 trans 4 + 本地回 AI 初态 + 清上下文）。

    与关键词结束、超时回转共用 `reset_conversation_to_ai`，不另起一套逻辑。
    """
    conv = db.get(Conversation, conv_id)
    if conv is None:
        return JSONResponse(envelope(0, "ok", {"closed": False, "reason": "not_found"}))
    client = None
    if conv.channel == "wecom_kf":
        try:
            client = get_kf_client()
        except FeatureDisabledError:
            client = None
    kf_ended = reset_conversation_to_ai(db, conv, client, reason="internal_close")
    return JSONResponse(
        envelope(
            0,
            "ok",
            {
                "closed": True,
                "conversationId": conv.id,
                "channel": conv.channel,
                "kfEnded": kf_ended,
            },
        )
    )

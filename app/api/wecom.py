"""企微回调（微信客服 kf）+ 主动发送内部接口。

回调链路与企微要求严格对齐，顺序不可调换：
1. `GET /wecom/callback/kf`：企微配置回调 URL 时的校验请求。参数是
   `msg_signature / timestamp / nonce / echostr`，其中 **echostr 是 AES 密文**，
   要解密后原样返回明文（返回 echostr 原文或 sha1 都会被判失败）；
2. `POST /wecom/callback/kf`：验签 → 解密 → 只处理 `kf_msg_or_event` 事件 →
   用回调里的 Token 调 `sync_msg` **先落库** → 立即返回 `success` →
   后台任务再跑 AI 回复/转人工（模型最慢 20s，不能卡住企微 5s 超时）。

为什么拉取放在响应之前、AI 放在响应之后：
- 回调里的 Token 10 分钟就失效，且消息有服务端保留期，落库必须"当场做"；
- AI 回复不是必须当场做：落库后即使进程重启也能从 `wecom_kf_inbound` 重放。

主动发送只开在 `/internal/v1/kf/messages`（回环 + HMAC），公网侧 Nginx 对
`/growth-api/internal/` 一律 404；没有"给任意 externalUserId 发消息"的公网入口。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.errors import AppError, FeatureDisabledError, envelope
from app.core.internal_auth import require_internal_auth
from app.core.logging import get_logger
from app.core.wecom_crypto import WeComCryptoError
from app.db.models import Conversation, Message
from app.db.session import get_db
from app.services import wecom_kf_flow
from app.services.ai_chat import new_id
from app.services.wecom_kf_client import WeComKfClient, WeComKfError

router = APIRouter(tags=["wecom"])
logger = get_logger(__name__)

SUPPORTED_MODES = {"kf", "external"}
MAX_OUTBOUND_CHARS = 1000


def _disabled(reason: str = "wecom_not_configured") -> JSONResponse:
    return JSONResponse(
        envelope(6005, "feature_disabled", {"reason": reason}), status_code=503
    )


def get_kf_client() -> WeComKfClient:
    """FastAPI 依赖：凭据不齐直接 6005；测试用 dependency_overrides 换成桩。"""
    settings = get_settings()
    if not settings.wecom_kf_ready:
        raise FeatureDisabledError("微信客服未配置（WECOM_MODE / corpId / 客服 Secret）")
    return WeComKfClient(
        settings.wecom_corp_id, settings.wecom_kf_secret, base_url=settings.wecom_kf_api_base
    )


@router.get("/wecom/callback/{mode}")
async def verify_callback(mode: str, request: Request) -> Response:
    settings = get_settings()
    if mode not in SUPPORTED_MODES or not settings.wecom_configured:
        return _disabled()
    if mode != "kf":
        return _disabled("wecom_external_not_implemented")

    params = request.query_params
    echostr = str(params.get("echostr") or "")
    try:
        crypto = wecom_kf_flow.crypto_from_settings(settings)
        if not crypto.verify(
            str(params.get("msg_signature") or ""),
            str(params.get("timestamp") or ""),
            str(params.get("nonce") or ""),
            echostr,
        ):
            raise WeComCryptoError("签名不匹配")
        plain = crypto.decrypt(echostr)
    except WeComCryptoError as exc:
        logger.warning("[wecom] 回调校验失败 reason=%s", str(exc)[:80])
        return PlainTextResponse("invalid signature", status_code=401)
    return PlainTextResponse(plain)


@router.post("/wecom/callback/{mode}")
async def receive_callback(
    mode: str,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    client: WeComKfClient = Depends(get_kf_client),
) -> Response:
    settings = get_settings()
    if mode not in SUPPORTED_MODES or not settings.wecom_configured:
        return _disabled()
    if mode != "kf":
        return _disabled("wecom_external_not_implemented")

    body = await request.body()
    # 只记长度：解密前的内容是用户消息，不进日志
    logger.info("[wecom] 收到回调 mode=%s bytes=%d", mode, len(body))
    params = request.query_params
    try:
        event = wecom_kf_flow.decrypt_callback(
            settings,
            str(params.get("msg_signature") or ""),
            str(params.get("timestamp") or ""),
            str(params.get("nonce") or ""),
            body,
        )
    except WeComCryptoError as exc:
        logger.warning("[wecom] 回调解密失败 reason=%s", str(exc)[:80])
        return PlainTextResponse("invalid signature", status_code=401)

    if event.get("Event") != wecom_kf_flow.CALLBACK_EVENT:
        # 其它事件（如客服账号授权变更 kf_account_auth_change）本轮不处理，但仍要回
        # success 停止重推。这里必须留痕：否则"回调收到了但没拉消息"在日志里完全空白，
        # 无法判断是企微没推还是有事件被忽略。只记事件名/长度/字段名，不记任何值。
        logger.info(
            "[wecom] 忽略非消息事件 event=%s bytes=%d agent_id=%s fields=%s",
            event.get("Event") or "<empty>",
            len(body),
            "y" if event.get("AgentID") else "n",
            ",".join(sorted(event.keys())),
        )
        return PlainTextResponse("success")

    open_kfid = event.get("OpenKfId") or ""
    sync_token = event.get("Token") or ""
    try:
        stored = wecom_kf_flow.pull_messages(db, client, open_kfid, sync_token)
    except WeComKfError as exc:
        # 非 200 让企微重推：拉取按 msgid 幂等，重推不会产生两条回复
        logger.warning("[wecom] sync_msg 失败 err=%s", str(exc)[:80])
        return PlainTextResponse("retry", status_code=500)

    logger.info("[wecom] 消息已落库 stored=%d", stored)
    if stored:
        background.add_task(_drain_queue, client)
    return PlainTextResponse("success")


def _drain_queue(client: WeComKfClient) -> None:
    """后台处理队列：用独立会话，避免与已结束的请求会话共享连接。

    一次回调可能带回几十条消息，这里分批处理到队列空为止（有上限，
    防止异常情况下后台任务无限占用单实例）。
    """
    from app.db.session import get_session_factory

    db = get_session_factory()()
    try:
        for _ in range(5):
            stats = wecom_kf_flow.process_pending(db, client, limit=50)
            if not sum(stats.values()):
                break
    except Exception as exc:  # noqa: BLE001 - 后台任务失败不能吞掉整个回调响应
        logger.warning("[kf] 队列处理异常：%s", type(exc).__name__)
    finally:
        db.close()


@router.post("/internal/v1/kf/messages")
async def internal_send_text(
    request: Request,
    _key: str = Depends(require_internal_auth),
    client: WeComKfClient = Depends(get_kf_client),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """promo/运营侧主动发消息（走内部 HMAC，公网不可达）。"""
    try:
        payload = await request.json()
    except ValueError:
        raise AppError("请求体不是合法 JSON", 6006, 400) from None
    if not isinstance(payload, dict):
        raise AppError("请求体必须是 JSON 对象", 6006, 400)

    external_userid = str(payload.get("externalUserId") or "").strip()
    text = str(payload.get("text") or "").strip()
    open_kfid = str(payload.get("openKfId") or "").strip() or get_settings().wecom_kf_open_kfid
    if not external_userid or len(external_userid) > 128:
        raise AppError("externalUserId 非法", 6006, 400)
    if not text or len(text) > MAX_OUTBOUND_CHARS:
        raise AppError("text 不能为空且不超过 1000 字", 6006, 400)
    if not open_kfid:
        raise AppError("openKfId 未配置（WECOM_KF_OPEN_KFID）", 6005, 503)

    try:
        msgid = client.send_text(external_userid, open_kfid, text)
    except WeComKfError as exc:
        logger.warning("[kf] 主动发送失败 err=%s", str(exc)[:80])
        raise AppError("微信客服发送失败", 6504, 503) from None

    _record_outbound(db, external_userid, text)
    return JSONResponse(envelope(0, "ok", {"msgId": msgid}))


def _record_outbound(db: Session, external_userid: str, text: str) -> None:
    """会话存在时把主动消息记进对话流；不存在则只发不落（客户还没发起过会话）。"""
    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel == wecom_kf_flow.CHANNEL,
            Conversation.channel_user_id == external_userid,
        )
        .order_by(Conversation.last_message_at.desc())
        .first()
    )
    if conv is None:
        return
    now = now_cn()
    db.add(
        Message(
            id=new_id("msg"),
            conversation_id=conv.id,
            channel=wecom_kf_flow.CHANNEL,
            direction="outbound",
            provider_msg_id=f"{wecom_kf_flow.CHANNEL}:out:{uuid.uuid4().hex}",
            content=text,
            occurred_at=now,
            created_at=now,
        )
    )
    conv.last_message_at = now
    db.commit()

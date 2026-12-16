"""企微回调骨架。

现在（企业认证 + 微信客服均未开通）：WECOM_TOKEN/AES_KEY 为空 → 一律 503，
但路由本身已就位。权限到位后只需配置环境变量 + 实现 adapter，**路由与 Nginx 都不用改**。

为什么先建路由：企微回调 URL 一旦配置就写死在后台，先占好路径可以避免后续返工。
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.core.config import get_settings
from app.core.errors import envelope
from app.core.logging import get_logger
from app.core.security import verify_wecom_signature

router = APIRouter(tags=["wecom"])
logger = get_logger(__name__)

SUPPORTED_MODES = {"kf", "external"}


def _disabled() -> JSONResponse:
    return JSONResponse(
        envelope(6005, "feature_disabled", {"reason": "wecom_not_configured"}), status_code=503
    )


@router.get("/wecom/callback/{mode}")
async def verify_callback(mode: str, request: Request) -> Response:
    """企微配置回调 URL 时的校验请求：需原样返回 echostr。"""
    settings = get_settings()
    if mode not in SUPPORTED_MODES or not settings.wecom_configured:
        return _disabled()

    params = request.query_params
    token = settings.wecom_token
    ok = verify_wecom_signature(
        token,
        str(params.get("timestamp", "")),
        str(params.get("nonce", "")),
        str(params.get("echostr", "")),
    )
    if not ok:
        logger.warning("[wecom] 回调校验签名不匹配", {"mode": mode})
        return PlainTextResponse("invalid signature", status_code=401)
    return PlainTextResponse(str(params.get("echostr", "")))


@router.post("/wecom/callback/{mode}")
async def receive_callback(mode: str, request: Request) -> Response:
    settings = get_settings()
    if mode not in SUPPORTED_MODES or not settings.wecom_configured:
        return _disabled()

    body = await request.body()
    # 只记长度：回调解密前的内容含用户消息，不能进日志
    logger.info("[wecom] 收到回调", {"mode": mode, "bytes": len(body)})
    return JSONResponse(envelope(0, "ok", {"mode": mode, "accepted": True}))

"""留资页（服务端渲染，无前端构建链）。

路径 `/p/{campaign_id}?ch=douyin&sig=...`：
- 同意勾选默认不勾，不勾则提交按钮禁用（前端）且后端强制校验（后端，前端可被绕过）；
- 提交后：调 promo `internal/leads`（由 promo 算 phoneHash）→ 用回传值写本地 leads；
- **快速失败**：promo 不可用时不落半条线索，页面 503 + "系统繁忙，请稍后重试"；
  promo 明确拒绝的 4xx（如手机号不可用）则回显它的原因（400）。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.core.assets import ASSET_VERSION
from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.consent import CONSENT_TEXT, CONSENT_TEXT_HASH, CONSENT_VERSION
from app.core.errors import AppError, envelope
from app.core.logging import get_logger
from app.core.signing import (
    MODE_ENFORCE,
    MODE_WARN,
    STATUS_INVALID,
    STATUS_MISSING,
    UNKNOWN_CHANNEL,
    resolve_sign,
)
from app.db.session import get_db
from app.services.ai_chat import GREETING_DEMO, QUICK_QUESTIONS
from app.services.leads import ConsentInput, create_lead
from app.services.promo_client import PromoClient

router = APIRouter(tags=["lead-form"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

CHANNELS = {"douyin", "xiaohongshu", "tieba", "wecom", "referral", "other"}

# 落地页开场白：只用于 H5 对话框的品牌口吻；企微客服仍用 ai_chat.GREETING_LIVE
H5_GREETING_LIVE = (
    "你好，我是金卢比网络的入驻小助手。做单流程、材料准备、驳回处理、审核进度，都可以直接问我。"
)

logger = get_logger(__name__)


def _resolve_channel(campaign_id: str, raw_channel: str, sig: str, exp: str) -> tuple[str, str]:
    """返回 (最终渠道, sign_status)。

    验签基于**原始** ch（归一后），先验签再做白名单收敛：否则改成一个不在白名单的
    渠道会被先折叠成 other，从而"看起来合规"却掩盖了篡改。
    """
    settings = get_settings()
    mode = (settings.lead_param_sign_mode or MODE_WARN).strip().lower()
    raw = (raw_channel or "").strip().lower()
    trusted, status = resolve_sign(
        settings.lead_param_signing_key, mode, campaign_id, raw, sig, exp
    )
    channel = raw if raw in CHANNELS else "other"

    if status in (STATUS_INVALID, STATUS_MISSING):
        # 灰度期就是要看见这些信号；日志只记渠道/活动/状态，不记签名原值
        logger.warning(
            "[sign] 渠道验签未通过 channel=%s campaign=%s status=%s mode=%s",
            channel,
            campaign_id,
            status,
            mode,
        )
        if mode == MODE_ENFORCE:
            # 不丢线索：只是把渠道降级为固定枚举，不参与 ROI 归因
            return UNKNOWN_CHANNEL, status
    return channel, status


def get_promo_client() -> PromoClient:
    return PromoClient()


def _render(request: Request, campaign_id: str, channel: str, *, error: str = "", success: bool = False,
            request_id: str = "", status_code: int = 200, sig: str = "", exp: str = "") -> HTMLResponse:
    # 必须用 (request, name, context) 新签名：Starlette 1.x 已移除旧的 (name, context) 形式，
    # 传旧签名时第一个参数被当成 request、context 被当成模板名，运行期报 unhashable type: 'dict'
    chat_mode = get_settings().ai_mode
    return templates.TemplateResponse(
        request,
        "lead_form.html",
        {
            "base_path": get_settings().public_base_path,
            # 静态资源内容指纹：URL 随内容变化，老用户不必强刷
            "asset_version": ASSET_VERSION,
            "campaign_id": campaign_id,
            "channel": channel,
            "consent_text": CONSENT_TEXT,
            "consent_version": CONSENT_VERSION,
            "request_id": request_id or uuid.uuid4().hex,
            "error": error,
            "success": success,
            "sig": sig,
            "exp": exp,
            # 答疑框：模式在服务端定，前端只负责渲染，不暴露任何密钥
            "chat_mode": chat_mode,
            "chat_badge": "AI 在线" if chat_mode == "live" else "演示模式：AI 暂未开启，可转人工",
            "chat_greeting": H5_GREETING_LIVE if chat_mode == "live" else GREETING_DEMO,
            "quick_questions": QUICK_QUESTIONS,
        },
        status_code=status_code,
        # 页面 HTML 不缓存：保证静态资源指纹能随发布立即生效，老用户不需要强刷
        headers={"Cache-Control": "no-store"},
    )


@router.get("/p/{campaign_id}", response_class=HTMLResponse)
def lead_form(
    request: Request,
    campaign_id: str,
    ch: str = Query("other"),
    sig: str = Query(""),
    exp: str = Query(""),
) -> HTMLResponse:
    channel, _status = _resolve_channel(campaign_id, ch, sig, exp)
    # sig/exp 原样回填到表单，提交时再验一次：光校验 GET 挡不住直接 POST 的攻击
    return _render(request, campaign_id, channel, sig=sig, exp=exp)


@router.post("/p/{campaign_id}", response_class=HTMLResponse)
def submit_lead(
    request: Request,
    campaign_id: str,
    phone: str = Form(""),
    agree: Optional[str] = Form(None),
    requestId: str = Form(""),
    ch: str = Form("other"),
    sig: str = Form(""),
    exp: str = Form(""),
    db: Session = Depends(get_db),
    promo: PromoClient = Depends(get_promo_client),
) -> HTMLResponse:
    channel, sign_status = _resolve_channel(campaign_id, ch, sig, exp)

    if agree is None:
        # 同意只来自勾选框：后端强制校验，前端 disabled 只是提示
        return _render(request, campaign_id, channel, error="请先勾选同意后再提交", request_id=requestId)

    try:
        result = create_lead(
            db,
            channel=channel,
            campaign_id=campaign_id,
            phone=phone,
            consent=ConsentInput(version=CONSENT_VERSION, text_hash=CONSENT_TEXT_HASH, source="h5_form"),
            client=promo,
            request_id=requestId,
            client_ip=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
            sign_status=sign_status,
        )
    except AppError as exc:
        # 页面要能直接看到这句提示，所以这里不用全局 JSON 信封兜底
        return _render(
            request,
            campaign_id,
            channel,
            error=exc.message,
            request_id=requestId,
            status_code=exc.status_code,
        )
    if result.lead is None or not result.normalized_phone:
        return _render(
            request, campaign_id, channel, error="手机号格式不正确，请检查后重试", request_id=requestId
        )

    return _render(request, campaign_id, channel, success=True, request_id=requestId, sig=sig, exp=exp)


@router.post("/api/leads", response_class=JSONResponse)
def submit_lead_json(
    request: Request,
    payload: dict,
    db: Session = Depends(get_db),
    promo: PromoClient = Depends(get_promo_client),
) -> JSONResponse:
    """给未来 H5/小程序用的 JSON 入口，字段与表单一致。

    promo 不可用时由全局 AppError 处理器返回 503 + 信封（code 6504），本地不落库。
    """
    agree = payload.get("agree")
    if agree is not True:
        return JSONResponse(envelope(6006, "请先勾选同意", None), status_code=400)

    campaign_id = str(payload.get("campaignId") or "")
    raw_ch = str(payload.get("ch") or "")
    raw_sig = str(payload.get("sig") or "")
    raw_exp = str(payload.get("exp") or "")
    channel, sign_status = _resolve_channel(campaign_id, raw_ch, raw_sig, raw_exp)

    result = create_lead(
        db,
        channel=channel,
        campaign_id=campaign_id,
        phone=str(payload.get("phone") or ""),
        consent=ConsentInput(version=CONSENT_VERSION, text_hash=CONSENT_TEXT_HASH, source="h5_form"),
        client=promo,
        request_id=str(payload.get("requestId") or ""),
        client_ip=request.client.host if request.client else "",
        user_agent=request.headers.get("user-agent", ""),
        sign_status=sign_status,
    )
    if result.lead is None:
        return JSONResponse(envelope(2004, "手机号不可用", {"reason": result.error_reason}), status_code=400)

    return JSONResponse(
        envelope(
            0,
            "ok",
            {
                "leadId": result.lead.id,
                "leadStatus": result.lead.lead_status,
                "matchStatus": result.lead.match_status,
                "promoSynced": True,
                "createdAt": result.lead.created_at.isoformat(),
                "serverTime": now_cn().isoformat(),
            },
        )
    )

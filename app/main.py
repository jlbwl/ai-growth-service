"""应用入口。

与 promo 的关系：
- 物理隔离：独立仓库、独立进程、独立数据库、独立密钥、独立发布（Nginx 只做 /growth-api/ 反代）；
- 逻辑打通：只通过 promo 的 /internal/v1/* 服务间接口（HMAC 签名）+ 事件游标拉取，绝不连它的库。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import chat, health, leads, wecom
from app.core.config import get_settings
from app.core.errors import AppError, envelope
from app.core.logging import configure_logging

BASE_DIR = Path(__file__).resolve().parent


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="AI 智能获客引流系统",
        version="0.1.0",
        # root_path 不在这里传：Nginx 已用 proxy_pass 剥掉 /growth-api 前缀，
        # 反代前缀由 ASGI 服务器处理（systemd 的 --root-path ${ROOT_PATH}）。
        # 实测 FastAPI(root_path=...) 在 starlette 1.x 下会让 app.mount 的子路由 404。
        docs_url=None if settings.app_env == "prod" else "/docs",
        openapi_url=None if settings.app_env == "prod" else "/openapi.json",
    )

    app.include_router(health.router)
    app.include_router(leads.router)
    app.include_router(wecom.router)
    app.include_router(chat.router)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:  # noqa: ANN001
        return JSONResponse(envelope(exc.code, exc.message, None), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def handle_unexpected(_request: Request, exc: Exception) -> JSONResponse:  # noqa: ANN001
        # 不把内部异常细节返回给浏览器；详情只进日志（已脱敏）
        return JSONResponse(envelope(6500, "服务器内部错误", None), status_code=500)

    return app


app = create_app()


def template_context(extra: dict) -> dict:  # pragma: no cover - 兼容旧调用
    ctx: dict[str, Any] = {"base_path": get_settings().public_base_path}
    ctx.update(extra)
    return ctx

"""应用入口。

与 promo 的关系：
- 物理隔离：独立仓库、独立进程、独立数据库、独立密钥、独立发布（Nginx 只做 /growth-api/ 反代）；
- 逻辑打通：只通过 promo 的 /internal/v1/* 服务间接口（HMAC 签名）+ 事件游标拉取，绝不连它的库。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from app.api import chat, health, internal_kb, internal_leads, leads, wecom
from app.core.config import get_settings
from app.core.errors import AppError, envelope
from app.core.logging import configure_logging, get_logger

BASE_DIR = Path(__file__).resolve().parent
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """启动时把知识库种子灌入空库；失败只告警，不阻断服务启动。

    迁移刚建表后第一次启动会执行一次；之后是三条存在性查询，开销可忽略。
    失败（如迁移未跑）时答疑会在首次读取时再兜底重试，避免因种子问题整站起不来。
    """
    from app.db.session import get_session_factory
    from app.services.kb_store import ensure_kb_seeded

    settings = get_settings()
    # 客服账号角色是"谁接待、按哪套边界说话"的唯一依据：配错就别启动。
    # 以前是"不等于 B 就归入驻"的静默兜底，新账号接入后口径全错还没人发现。
    if settings.wecom_kf_ready:
        roles_error = settings.wecom_kf_roles_error
        if roles_error:
            raise RuntimeError(f"微信客服角色映射配置错误：{roles_error}")

    try:
        with get_session_factory()() as db:
            ensure_kb_seeded(db)
    except Exception as exc:  # noqa: BLE001 - 启动期不因种子失败阻断主链路
        logger.warning("[kb] 启动种子检查失败：%s", type(exc).__name__)

    # 向量索引：磁盘有当前版本的索引就直接加载（不调外网），缺失/损坏才重建。
    # 重建失败只告警：答疑会按"未命中"转人工，但不影响留资、身份验证、企微等其它能力。
    from app.services import kb_index, kb_store

    try:
        with get_session_factory()() as db:
            kb_index.ensure(kb_store.load_published(db))
    except Exception as exc:  # noqa: BLE001 - 索引不可用不等于服务不可用
        logger.warning("[kb] 启动向量索引不可用（检索将按未命中处理）：%s", type(exc).__name__)

    # 人工接管超时 → 交还 AI（企微只允许 3→4 结束会话，见 reclaim_idle_handoffs）
    from app.services import wecom_kf_flow

    wecom_kf_flow.start_reclaim_worker()
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="AI 智能获客引流系统",
        version="0.1.0",
        lifespan=lifespan,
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
    app.include_router(internal_kb.router)
    app.include_router(internal_leads.router)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.middleware("http")
    async def static_cache_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """静态资源缓存策略：带 ?v= 指纹的长缓存，不带指纹的每次校验。

        模板已给 style.css / chat.js / lead_form.js 加内容指纹；这样内容一变 URL 就变，
        老用户不会继续用旧缓存，也不需要手动强刷。没有指纹的旧链接仍走 ETag 校验，
        不会把过期文件长期留在浏览器里。
        """
        response = await call_next(request)
        # 线上 uvicorn 以 --root-path /growth-api 运行，scope["path"] 会带前缀
        # （/growth-api/static/style.css），不能用 startswith("/static/") 判断。
        if "/static/" in request.scope.get("path", ""):
            if request.query_params.get("v"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:  # noqa: ANN001
        return JSONResponse(envelope(exc.code, exc.message, exc.data), status_code=exc.status_code)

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

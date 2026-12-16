"""健康检查：/health 为就绪探针（含 DB），/health/live 为存活探针（不碰外部依赖）。"""

from __future__ import annotations

from fastapi import APIRouter

from app.core.config import get_settings
from app.core.errors import envelope
from app.db.session import ping_db

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live() -> dict:
    return envelope(0, "ok", {"status": "live"})


@router.get("/health")
def health() -> dict:
    settings = get_settings()
    db_ok = ping_db()
    data = {
        "ready": db_ok,
        "degraded": not db_ok,
        "env": settings.app_env,
        "checks": {
            "db": {"ok": db_ok},
            "wecom": {"configured": settings.wecom_configured, "mode": settings.wecom_mode},
            "promo": {"configured": bool(settings.internal_keys)},
        },
    }
    return envelope(0 if db_ok else 6503, "ok" if db_ok else "degraded", data)

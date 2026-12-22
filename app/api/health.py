"""健康检查：/health 为就绪探针（含 DB），/health/live 为存活探针（不碰外部依赖）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import envelope
from app.db.session import get_db, ping_db
from app.services import kb, kb_index, kb_store

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live() -> dict:
    return envelope(0, "ok", {"status": "live"})


@router.get("/health")
def health(db: Session = Depends(get_db)) -> dict:
    settings = get_settings()
    db_ok = ping_db()
    if db_ok:
        try:
            kb_data = kb_store.load_published(db)
        except Exception:  # noqa: BLE001 - 健康检查不能因知识库读取失败而 500
            kb_data = kb.load_seed_kb()
    else:
        kb_data = kb.load_seed_kb()
    # 索引状态只读内存，不在健康检查里触发 embedding/建索引（那是启动与发布的事）
    index_info = kb_index.status()
    data = {
        "ready": db_ok,
        "degraded": not db_ok,
        "env": settings.app_env,
        "checks": {
            "db": {"ok": db_ok},
            "wecom": {"configured": settings.wecom_configured, "mode": settings.wecom_mode},
            "promo": {"configured": bool(settings.internal_keys)},
            # 只暴露"是否可用/模式/知识库版本"，绝不回显密钥
            "ai": {
                "mode": settings.ai_mode,
                "enabled": settings.llm_ready,
                "model": settings.llm_model if settings.llm_ready else "",
                "kbVersion": kb_data.version,
                "kbEntries": len(kb_data.entries),
                "index": {
                    "ready": index_info is not None,
                    "version": index_info.version if index_info else "",
                    "entries": index_info.entries if index_info else 0,
                    "model": index_info.model if index_info else "",
                },
            },
        },
    }
    return envelope(0 if db_ok else 6503, "ok" if db_ok else "degraded", data)

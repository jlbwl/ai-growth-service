"""promo → growth 的入站 internal 鉴权（HMAC-SHA256，与现有契约同构）。

签名串（固定 6 段，顺序不可变）：
    METHOD\nPATH\nQUERY\nTIMESTAMP\nNONCE\nSHA256_HEX(BODY)

与 promo 侧 `internal/auth/hmac.ts` 逐字节一致：
- QUERY 按 key 字典序升序、URL 编码后拼接；无 query 为空串；
- BODY 是原始字节（GET 空串也要参与），先 SHA256 再小写 hex；
- 四个头：X-Jlb-Key-Id / X-Jlb-Timestamp / X-Jlb-Nonce / X-Jlb-Signature；
- 时间窗 ±300s，nonce 600s 去重（growth 无 Redis，用 `internal_nonces` 唯一键）。

校验失败一律 401 + 固定文案「未授权」，原因只进日志：不给探测者区分
"时间戳错 / 密钥错 / nonce 重放"的信号（与 promo 侧一致）。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import timedelta
from typing import Dict
from urllib.parse import parse_qsl, urlencode

from fastapi import Depends, Request
from sqlalchemy import delete, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.models import InternalNonce
from app.db.session import get_db

logger = get_logger(__name__)

TIMESTAMP_WINDOW_SECONDS = 300
NONCE_TTL_SECONDS = 600

HEADER_KEY_ID = "x-jlb-key-id"
HEADER_TIMESTAMP = "x-jlb-timestamp"
HEADER_NONCE = "x-jlb-nonce"
HEADER_SIGNATURE = "x-jlb-signature"

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def unauthorized() -> AppError:
    return AppError("未授权", 6001, 401)


def feature_disabled() -> AppError:
    return AppError("功能未开启", 6005, 403)


def canonical_query(raw_query: str) -> str:
    if not raw_query:
        return ""
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    pairs.sort(key=lambda item: item[0])
    return urlencode(pairs)


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_canonical(
    method: str, path: str, query: str, timestamp: str, nonce: str, body: bytes
) -> str:
    return "\n".join([method.upper(), path, canonical_query(query), timestamp, nonce, sha256_hex(body)])


def canonical_path(request: Request, root_path: str) -> str:
    """签名路径统一为应用内路径：剥掉 uvicorn `--root-path` 前缀。

    线上 uvicorn 带 `--root-path /growth-api`，`request.url.path` 会带该前缀；
    而 promo 侧按契约签的是 `/internal/v1/kb/*`，两侧必须逐字节一致。
    """
    path = request.scope.get("path") or request.url.path
    root = (root_path or "").rstrip("/")
    if root and path.startswith(root + "/"):
        return path[len(root) :]
    return path


def sign(secret: str, canonical: str) -> str:
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_signature(keys: Dict[str, str], key_id: str, provided: str, canonical: str) -> bool:
    secret = keys.get((key_id or "").strip())
    if not secret:
        return False
    expected = sign(secret, canonical)
    return hmac.compare_digest(expected, (provided or "").strip().lower())


def _enforce_loopback(request: Request) -> None:
    settings = get_settings()
    if not settings.growth_internal_loopback_only or settings.app_env == "test":
        return
    host = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
    if host not in _LOOPBACK_HOSTS or forwarded:
        raise unauthorized()


def _remember_nonce(db: Session, key_id: str, nonce: str) -> None:
    now = now_cn()
    db.execute(delete(InternalNonce).where(InternalNonce.expires_at < now))
    try:
        db.execute(
            insert(InternalNonce).values(
                key_id=key_id,
                nonce=nonce,
                expires_at=now + timedelta(seconds=NONCE_TTL_SECONDS),
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise unauthorized() from None


async def require_internal_auth(request: Request, db: Session = Depends(get_db)) -> str:
    """FastAPI 依赖：通过后返回 keyId；任何失败抛 AppError（401/403）。"""
    settings = get_settings()
    keys = settings.inbound_internal_keys
    if not settings.growth_internal_api_enabled or not keys:
        raise feature_disabled()

    _enforce_loopback(request)

    key_id = (request.headers.get(HEADER_KEY_ID) or "").strip()
    timestamp = (request.headers.get(HEADER_TIMESTAMP) or "").strip()
    nonce = (request.headers.get(HEADER_NONCE) or "").strip()
    signature = (request.headers.get(HEADER_SIGNATURE) or "").strip()
    if len(nonce) < 8 or len(nonce) > 64:
        logger.warning("[internal] nonce 缺失或长度非法 path=%s", request.url.path)
        raise unauthorized()

    try:
        ts = int(timestamp)
    except ValueError:
        logger.warning("[internal] 时间戳非法 path=%s", request.url.path)
        raise unauthorized() from None
    if abs(int(time.time()) - ts) > TIMESTAMP_WINDOW_SECONDS:
        logger.warning("[internal] 时间戳超窗 path=%s", request.url.path)
        raise unauthorized()

    body = await request.body()
    canonical = build_canonical(
        request.method,
        canonical_path(request, settings.root_path),
        request.url.query,
        timestamp,
        nonce,
        body,
    )
    if not verify_signature(keys, key_id, signature, canonical):
        logger.warning("[internal] 验签失败 path=%s keyId=%s", request.url.path, key_id[:16])
        raise unauthorized()

    _remember_nonce(db, key_id, nonce)
    return key_id

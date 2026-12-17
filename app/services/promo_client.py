"""promo internal 客户端（HMAC-SHA256）。

签名串（与契约一致，缺一不可）：
    METHOD\nPATH\nQUERY\nTIMESTAMP\nNONCE\nSHA256_HEX(BODY)

要点：
- QUERY 必须按 key 字典序升序拼接，空串表示无 query；
- body 用**原始字节**算 SHA256（不要先 json.dumps 再改格式）；
- 四个头：X-Jlb-Key-Id / X-Jlb-Timestamp / X-Jlb-Nonce / X-Jlb-Signature；
- 时间窗 ±300s，本机时钟必须准（部署时校验 NTP）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class PromoError(RuntimeError):
    """promo 返回非 2xx 或网络失败。code 为 promo 信封里的业务码（若有）。"""

    def __init__(self, message: str, status_code: int = 0, code: int = 0, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


def canonical_query(query: str) -> str:
    if not query:
        return ""
    pairs = [p for p in query.split("&") if p]
    pairs.sort(key=lambda p: p.split("=", 1)[0])
    return "&".join(pairs)


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_canonical(method: str, path: str, query: str, timestamp: str, nonce: str, body: bytes) -> str:
    return "\n".join([method.upper(), path, canonical_query(query), timestamp, nonce, sha256_hex(body)])


def sign(secret: str, canonical: str) -> str:
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


class PromoClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        keys: Optional[Dict[str, str]] = None,
        key_id: str = "",
        timeout_ms: Optional[int] = None,
        max_retries: int = 2,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.promo_base_url).rstrip("/")
        self.keys = keys if keys is not None else settings.internal_keys
        self.key_id = key_id or settings.promo_internal_key_id
        self.timeout = (timeout_ms or settings.promo_timeout_ms) / 1000
        self.max_retries = max_retries
        self._transport = transport

    # ---- 底层 ----
    def _pick_key(self) -> Tuple[str, str]:
        if not self.keys:
            raise PromoError("PROMO_INTERNAL_KEYS 未配置", retryable=False)
        kid = self.key_id or next(iter(self.keys))
        secret = self.keys.get(kid)
        if not secret:
            raise PromoError(f"未找到 keyId={kid} 的 secret", retryable=False)
        return kid, secret

    def _headers(self, method: str, path: str, query: str, body: bytes) -> Dict[str, str]:
        kid, secret = self._pick_key()
        ts = str(int(time.time()))
        nonce = uuid.uuid4().hex
        canonical = build_canonical(method, path, query, ts, nonce, body)
        return {
            "X-Jlb-Key-Id": kid,
            "X-Jlb-Timestamp": ts,
            "X-Jlb-Nonce": nonce,
            "X-Jlb-Signature": sign(secret, canonical),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        query = urlencode(sorted((params or {}).items())) if params else ""
        if json_body is None:
            body = b""
        else:
            body = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        attempt = 0
        last_error: Optional[PromoError] = None

        while attempt <= self.max_retries:
            attempt += 1
            headers = self._headers(method, path, query, body)
            try:
                with httpx.Client(
                    timeout=self.timeout, transport=self._transport, trust_env=False
                ) as client:
                    resp = client.request(method, url, content=body, headers=headers)
            except httpx.HTTPError as exc:  # 网络层：可重试
                last_error = PromoError(f"请求 promo 失败：{type(exc).__name__}", retryable=True)
                self._sleep(attempt)
                continue

            if resp.status_code >= 500 or resp.status_code == 429:
                last_error = PromoError(
                    f"promo 暂时不可用：{resp.status_code}", resp.status_code, retryable=True
                )
                self._sleep(attempt)
                continue

            try:
                payload = resp.json()
            except ValueError:
                raise PromoError(f"promo 返回非 JSON（{resp.status_code}）", resp.status_code) from None

            if resp.status_code >= 400:
                code = int(payload.get("code") or 0)
                # 4xx 不重试：签名/参数问题重试也没用
                raise PromoError(str(payload.get("message") or "promo 返回错误"), resp.status_code, code)

            if int(payload.get("code") or 0) != 0:
                raise PromoError(
                    str(payload.get("message") or "promo 业务失败"),
                    resp.status_code,
                    int(payload.get("code") or 0),
                )

            data = payload.get("data")
            return data if isinstance(data, dict) else {}

        raise last_error or PromoError("promo 请求失败")

    @staticmethod
    def _sleep(attempt: int) -> None:
        # 指数退避 + 抖动，避免同时重试打爆 promo
        time.sleep(min(0.2 * (2 ** (attempt - 1)), 2.0) * (0.5 + random.random()))  # noqa: S311 仅抖动

    # ---- 业务端点（与契约一一对应） ----
    def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/internal/v1/leads", json_body=payload)

    def lookup_identity(self, phone_hash: str) -> Dict[str, Any]:
        return self._request("GET", "/internal/v1/identities/lookup", params={"phoneHash": phone_hash})

    def fetch_events(
        self, cursor: int = 0, limit: int = 100, upper_bound: int = 0, types: Optional[str] = None
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"cursor": cursor, "limit": limit}
        if upper_bound:
            params["upperBound"] = upper_bound
        if types:
            params["types"] = types
        return self._request("GET", "/internal/v1/events", params=params)

    def revoke_consent(self, phone_hash: str, reason: str, requested_at: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/internal/v1/consent/revoke",
            json_body={"phoneHash": phone_hash, "reason": reason, "requestedAt": requested_at},
        )

    # ---- 对话内身份验证：短信代理发送 / 校验（growth 不持有短信密钥）----
    def send_sms_code(
        self, phone: str, scene: str, request_id: str, source_ip: str = ""
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/internal/v1/sms/send",
            json_body={
                "phone": phone,
                "scene": scene,
                "requestId": request_id,
                "sourceIp": source_ip,
            },
        )

    def verify_sms_code(self, phone: str, code: str, scene: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/internal/v1/sms/verify",
            json_body={"phone": phone, "code": code, "scene": scene},
        )

    def fetch_commission_summary(
        self,
        promo_user_id: str,
        limit: int = 3,
        channel: str = "",
        channel_user_id: str = "",
    ) -> Dict[str, Any]:
        """按 promo_user_id 查本人佣金/结算摘要（promo 侧写审计 + 限流）。"""
        return self._request(
            "GET",
            "/internal/v1/commission/summary",
            params={
                "userId": promo_user_id,
                "limit": limit,
                "channel": channel,
                "channelUserId": channel_user_id,
            },
        )

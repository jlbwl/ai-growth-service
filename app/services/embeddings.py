"""Embedding 客户端：DashScope OpenAI 兼容 `/embeddings`（默认 text-embedding-v3）。

为什么 httpx 直连、不引 SDK：与 `llm_client` 保持同一套传输/重试/密钥边界，
本项目对 embedding 的用法只有"把一批短文本转成向量"，不需要框架。

边界：
- 只做传输与重试，不做任何业务判断（阈值、top-k、降级都在 kb_index / ai_chat）；
- 密钥只从 Settings 读，日志和异常信息里都不出现；
- 失败统一抛 `EmbeddingError`：检索层按"未命中"处理并转人工，绝不向上冒成 500；
- 测试用 `set_embedding_client()` 注入桩，不能依赖外网（见 tests/conftest.py）。
"""

from __future__ import annotations

import random
import time
from typing import Any, Dict, List, Optional, Protocol, Sequence, runtime_checkable

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class EmbeddingError(RuntimeError):
    """向量化不可用（网络/超时/鉴权/响应结构不符/维度不符）。"""


@runtime_checkable
class EmbeddingClient(Protocol):
    """可替换的 embedding 实现（生产走 DashScope，测试走固定桩）。"""

    name: str
    dim: int

    def embed(self, texts: Sequence[str]) -> List[List[float]]: ...


# 单次请求最多 10 条（DashScope text-embedding-v3 的批量上限）；
# 单条截断到 4000 字符：知识条目正文最多 300 字，这里只是防御异常长文本。
_MAX_BATCH = 10
_MAX_INPUT_CHARS = 4000


class DashScopeEmbeddingClient:
    """OpenAI 兼容 /embeddings 客户端。"""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        dim: Optional[int] = None,
        timeout_ms: Optional[int] = None,
        max_retries: Optional[int] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self._api_key = (api_key if api_key is not None else settings.dashscope_api_key).strip()
        self.base_url = (base_url or settings.dashscope_base_url).rstrip("/")
        self.name = model or settings.embedding_model
        self.dim = int(dim or settings.embedding_dim)
        self.timeout = (timeout_ms or settings.embedding_timeout_ms) / 1000
        self.max_retries = max_retries if max_retries is not None else settings.embedding_max_retries
        self._transport = transport
        self.last_usage: Dict[str, Any] = {}

    @property
    def _url(self) -> str:
        return f"{self.base_url}/embeddings"

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        if not self._api_key:
            raise EmbeddingError("Embedding 未配置密钥")
        values = [str(text or "")[:_MAX_INPUT_CHARS].strip() or "（空）" for text in texts]
        if not values:
            return []
        vectors: List[List[float]] = []
        for start in range(0, len(values), _MAX_BATCH):
            vectors.extend(self._embed_batch(values[start : start + _MAX_BATCH]))
        return vectors

    def _embed_batch(self, batch: List[str]) -> List[List[float]]:
        payload = {
            "model": self.name,
            "input": batch,
            "dimensions": self.dim,
            "encoding_format": "float",
        }
        deadline = time.monotonic() + self.timeout
        max_attempts = min(2, max(0, self.max_retries)) + 1
        last_error = "unknown"
        for attempt in range(max_attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with httpx.Client(timeout=remaining, transport=self._transport) as client:
                    resp = client.post(self._url, json=payload, headers=self._headers)
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
                if attempt + 1 < max_attempts and deadline - time.monotonic() > 0.2:
                    self._sleep(attempt)
                    continue
                raise EmbeddingError(f"请求 embedding 失败：{last_error}") from None

            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = f"status={resp.status_code}"
                if attempt + 1 < max_attempts and deadline - time.monotonic() > 0.2:
                    self._sleep(attempt)
                    continue
                raise EmbeddingError(f"embedding 暂时不可用：{last_error}")

            if resp.status_code >= 400:
                # 不回显响应体（可能含密钥线索）
                raise EmbeddingError(f"embedding 返回错误：status={resp.status_code}")

            return self._parse(resp, len(batch))

        raise EmbeddingError(f"embedding 请求失败：{last_error}")

    def _parse(self, resp: httpx.Response, expected: int) -> List[List[float]]:
        try:
            body = resp.json()
            data = body["data"]
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            vectors = [[float(x) for x in item["embedding"]] for item in ordered]
        except (ValueError, KeyError, IndexError, TypeError):
            raise EmbeddingError("embedding 响应结构不符") from None
        if len(vectors) != expected:
            raise EmbeddingError("embedding 返回条数与请求不符")
        for vector in vectors:
            if len(vector) != self.dim:
                raise EmbeddingError(f"embedding 维度不符：期望 {self.dim}")
        usage = body.get("usage")
        self.last_usage = usage if isinstance(usage, dict) else {}
        return vectors

    @staticmethod
    def _sleep(attempt: int) -> None:
        time.sleep(min(0.4 * (2**attempt), 3.0) * (0.5 + random.random()))  # noqa: S311 仅抖动


_OVERRIDE: Optional[EmbeddingClient] = None


def get_embedding_client() -> EmbeddingClient:
    """检索层取 embedding 实现的唯一入口；测试用 set_embedding_client 注入桩。"""
    return _OVERRIDE if _OVERRIDE is not None else DashScopeEmbeddingClient()


def set_embedding_client(client: Optional[EmbeddingClient]) -> None:
    """测试/离线评测用：注入或清除 embedding 桩（None = 回到生产客户端）。"""
    global _OVERRIDE
    _OVERRIDE = client

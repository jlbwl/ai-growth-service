"""知识库向量索引：FAISS + 磁盘持久化 + 自动重建。

选型 FAISS 而不是 ChromaDB：
- 线上每个 release 自带 venv，ChromaDB 会带 onnxruntime/tokenizers（数百 MB）并且默认
  捆绑一个英文 embedding 模型；FAISS wheel 只依赖 numpy，切 release 时装得上、体积可控；
- 知识条目只有几十条，`IndexFlatIP`（归一化向量内积 = 余弦）足够，不需要 ANN。

一致性：
- 索引按 `kbVersion + 条目内容 hash + embedding 模型/维度` 校验；
- 落点在 `KB_INDEX_DIR`（生产 `shared/kb_index`），**不写 release 目录**：发布目录不可变，
  回滚不会丢索引；release 切换后仍读同一份共享索引；
- 发布成功后 `kb_store.publish()` 主动重建；启动时若索引缺失/损坏/模型变更则自动重建；
- 重建失败不影响发布，也不阻断启动：检索层按"未命中"处理并转人工（见 ai_chat）。

这里只做"向量化 + 建索引 + 检索"，阈值和 top-k 在 `kb.py`，业务降级在 `ai_chat.py`。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.core.clock import now_cn
from app.core.config import get_settings
from app.core.logging import get_logger
from app.services import kb
from app.services.embeddings import EmbeddingClient, EmbeddingError, get_embedding_client

logger = get_logger(__name__)

try:  # faiss/numpy 是新增依赖；缺失时只降级，不让整个服务起不来
    import faiss  # type: ignore[import-untyped]
    import numpy as np
except ImportError:  # pragma: no cover - 生产 requirements 已固定安装
    faiss = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]


class IndexUnavailable(RuntimeError):
    """向量索引不可用（faiss/numpy 缺失或索引文件损坏）。"""


@dataclass(frozen=True)
class IndexInfo:
    version: str
    model: str
    dim: int
    entries: int


@dataclass
class _VectorIndex:
    info: IndexInfo
    content_hash: str
    entry_ids: Tuple[str, ...]
    entries: Dict[str, kb.KbEntry]
    handle: Any


_CACHE: Dict[str, _VectorIndex] = {}
_LOCK = threading.RLock()


def _require_numeric() -> None:
    if faiss is None or np is None:
        raise IndexUnavailable("faiss/numpy 未安装")


def entry_text(entry: kb.KbEntry) -> str:
    """送进 embedding 的条目文本：标题 + 正文 + 关键词，一段一换行。"""
    keywords = " ".join(entry.keywords)
    return f"{entry.title}\n{entry.body}\n{keywords}".strip()


def content_hash(entries: Sequence[kb.KbEntry]) -> str:
    """条目内容指纹：同版本号但内容被手改时也能触发重建。"""
    payload = "\n\x00".join(f"{entry.id}\x01{entry_text(entry)}" for entry in entries)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _index_dir() -> Path:
    return Path(get_settings().kb_index_dir).expanduser()


def _paths(version: str) -> Tuple[Path, Path]:
    base = _index_dir()
    return base / f"index-{version}.faiss", base / f"meta-{version}.json"


def _normalize(vector: Any) -> Any:
    _require_numeric()
    norm = float(np.linalg.norm(vector))
    if norm <= 0:
        return None
    return vector / norm


def _load(
    kb_data: kb.KnowledgeBase,
    content_hash_value: str,
    model: str,
    dim: int,
) -> Optional[_VectorIndex]:
    """从磁盘读索引；版本/模型/维度/内容指纹/条目集合任一不符都当缺失。"""
    _require_numeric()
    index_path, meta_path = _paths(kb_data.version)
    if not index_path.is_file() or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if (
            str(meta.get("version") or "") != kb_data.version
            or str(meta.get("model") or "") != model
            or int(meta.get("dim") or 0) != dim
            or str(meta.get("contentHash") or "") != content_hash_value
        ):
            return None
        entry_ids = [str(item) for item in meta.get("entryIds") or []]
        expected = [entry.id for entry in kb_data.entries]
        if entry_ids != expected:
            return None
        handle = faiss.read_index(str(index_path))
        if int(handle.d) != dim or int(handle.ntotal) != len(expected):
            return None
        entries = {entry.id: entry for entry in kb_data.entries}
        return _VectorIndex(
            info=IndexInfo(
                version=kb_data.version, model=model, dim=dim, entries=len(expected)
            ),
            content_hash=content_hash_value,
            entry_ids=tuple(expected),
            entries=entries,
            handle=handle,
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        logger.warning("[kb] 向量索引读取失败，按缺失重建")
        return None


def _build(
    kb_data: kb.KnowledgeBase,
    content_hash_value: str,
    embedder: EmbeddingClient,
    dim: int,
) -> _VectorIndex:
    """调用 embedding 批量向量化后建 FAISS 索引（不落盘）。"""
    _require_numeric()
    texts = [entry_text(entry) for entry in kb_data.entries]
    vectors = embedder.embed(texts)
    if len(vectors) != len(texts):
        raise EmbeddingError("embedding 返回条数与知识条目数不符")
    matrix = np.asarray(vectors, dtype="float32")
    if matrix.ndim != 2 or int(matrix.shape[1]) != dim:
        raise EmbeddingError("embedding 维度与配置不符")
    # 内积检索前先做 L2 归一化：IndexFlatIP 的分数即余弦相似度。
    faiss.normalize_L2(matrix)
    handle = faiss.IndexFlatIP(dim)
    handle.add(matrix)
    return _VectorIndex(
        info=IndexInfo(
            version=kb_data.version, model=embedder.name, dim=dim, entries=len(texts)
        ),
        content_hash=content_hash_value,
        entry_ids=tuple(entry.id for entry in kb_data.entries),
        entries={entry.id: entry for entry in kb_data.entries},
        handle=handle,
    )


def _persist(index: _VectorIndex) -> None:
    """尽力写盘：目录不可写只告警，内存索引仍然可用。"""
    index_path, meta_path = _paths(index.info.version)
    try:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(
            prefix=f".{index_path.name}.", dir=str(index_path.parent)
        )
        os.close(handle)
        try:
            faiss.write_index(index.handle, tmp_name)
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, index_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        meta = {
            "version": index.info.version,
            "model": index.info.model,
            "dim": index.info.dim,
            "contentHash": index.content_hash,
            "entryIds": list(index.entry_ids),
            "createdAt": now_cn().isoformat(),
        }
        raw = json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
        fd, meta_tmp = tempfile.mkstemp(prefix=f".{meta_path.name}.", dir=str(meta_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
            os.chmod(meta_tmp, 0o644)
            os.replace(meta_tmp, meta_path)
        except BaseException:
            try:
                os.unlink(meta_tmp)
            except OSError:
                pass
            raise
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("[kb] 向量索引写盘失败（内存索引仍可用）：%s", type(exc).__name__)


def ensure(kb_data: kb.KnowledgeBase, embedder: Optional[EmbeddingClient] = None) -> _VectorIndex:
    """取当前版本索引：内存 → 磁盘 → 重建。

    重建需要调用 embedding API；失败抛 EmbeddingError，由调用方降级。
    """
    _require_numeric()
    model = (embedder or get_embedding_client()).name
    dim = int(get_settings().embedding_dim)
    digest = content_hash(kb_data.entries)
    with _LOCK:
        cached = _CACHE.get(kb_data.version)
        if (
            cached is not None
            and cached.content_hash == digest
            and cached.info.model == model
            and cached.info.dim == dim
        ):
            return cached
        client = embedder or get_embedding_client()
        loaded = _load(kb_data, digest, client.name, dim)
        if loaded is not None:
            _CACHE[kb_data.version] = loaded
            return loaded
        built = _build(kb_data, digest, client, dim)
        _persist(built)
        _CACHE[kb_data.version] = built
        logger.info(
            "[kb] 向量索引已就绪 version=%s entries=%d model=%s dim=%d",
            built.info.version,
            built.info.entries,
            built.info.model,
            built.info.dim,
        )
        return built


def rebuild(kb_data: kb.KnowledgeBase, embedder: Optional[EmbeddingClient] = None) -> IndexInfo:
    """发布后强制重建（版本变化时 ensure 本就会重建；这里显式清缓存保证换了模型/维度也生效）。"""
    with _LOCK:
        _CACHE.pop(kb_data.version, None)
    return ensure(kb_data, embedder=embedder).info


def rank_candidates(
    kb_data: kb.KnowledgeBase,
    question: str,
    candidates: int = 10,
    embedder: Optional[EmbeddingClient] = None,
) -> List[kb.Hit]:
    """问题向量化后在索引里取 top-N 候选（含低于阈值的分数，供澄清提示与 trace 使用）。"""
    _require_numeric()
    client = embedder or get_embedding_client()
    index = ensure(kb_data, embedder=client)
    vector = _normalize(np.asarray(client.embed([question])[0], dtype="float32"))
    if vector is None:
        return []
    k = max(1, min(int(candidates), len(index.entry_ids)))
    scores, positions = index.handle.search(vector.reshape(1, -1), k)
    hits: List[kb.Hit] = []
    for score, position in zip(scores[0], positions[0], strict=False):
        if int(position) < 0:
            continue
        entry = index.entries.get(index.entry_ids[int(position)])
        if entry is None:
            continue
        hits.append(kb.Hit(entry=entry, score=round(float(score), 4)))
    return hits


def invalidate(version: Optional[str] = None) -> None:
    """清内存缓存（发布后调用；磁盘文件按版本保留，便于回滚排查）。"""
    with _LOCK:
        if version:
            _CACHE.pop(version, None)
        else:
            _CACHE.clear()


def reset_cache() -> None:
    """测试用：清空内存缓存（磁盘落点由 KB_INDEX_DIR 指向临时目录）。"""
    invalidate()


def status() -> Optional[IndexInfo]:
    """健康检查只读：不触发向量化/建索引。"""
    with _LOCK:
        if not _CACHE:
            return None
        return next(iter(_CACHE.values())).info

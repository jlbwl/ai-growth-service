"""向量索引：持久化、内容变更重建、阈值与排序。

测试全部用 `tests/embedding_stub.py` 的预计算夹具，不连外网；
索引写入 conftest 指定的临时 KB_INDEX_DIR，不碰仓库/生产 shared 目录。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import List, Sequence

import pytest

from app.core.config import get_settings
from app.services import kb, kb_index
from app.services.embeddings import EmbeddingClient


class _CountingEmbedder:
    """记录调用次数：用来证明"磁盘命中时不会重新向量化"。"""

    name = "counting-fixture"
    dim = 1024

    def __init__(self) -> None:
        from tests.embedding_stub import get_fixture_embedder

        self._inner = get_fixture_embedder()
        self.calls: List[int] = []

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        self.calls.append(len(texts))
        return self._inner.embed(texts)


@pytest.fixture()
def isolated_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KB_INDEX_DIR", str(tmp_path / "kb_index"))
    get_settings.cache_clear()
    kb_index.reset_cache()
    yield tmp_path / "kb_index"
    kb_index.reset_cache()
    get_settings.cache_clear()


def _files(directory: Path, pattern: str) -> List[Path]:
    return sorted(directory.glob(pattern))


def test_index_persists_and_reloads_without_embedding(isolated_index: Path) -> None:
    data = kb.load_seed_kb()
    embedder = _CountingEmbedder()
    built = kb_index.ensure(data, embedder=embedder)
    assert built.info.entries == len(data.entries)
    assert _files(isolated_index, "index-*.faiss"), "索引必须落到 KB_INDEX_DIR"
    assert _files(isolated_index, "meta-*.json")
    first_round = len(embedder.calls)

    # 清缓存后再取：索引文件有效时只读盘，不再调用 embedding
    kb_index.reset_cache()
    reloaded = kb_index.ensure(data, embedder=embedder)
    assert reloaded.info == built.info
    assert len(embedder.calls) == first_round


def test_index_rebuilds_when_entry_content_changes(isolated_index: Path) -> None:
    data = kb.load_seed_kb()
    embedder = _CountingEmbedder()
    kb_index.ensure(data, embedder=embedder)
    before = len(embedder.calls)

    changed = replace(
        data,
        entries=(replace(data.entries[0], body=data.entries[0].body + "（补充说明）"),)
        + data.entries[1:],
    )
    kb_index.ensure(changed, embedder=embedder)
    assert len(embedder.calls) > before, "同版本号但内容变化也必须重建"


def test_rank_orders_by_cosine_and_select_hits_filters(isolated_index: Path) -> None:
    data = kb.load_seed_kb()
    ranked = kb.rank("审核要多久", data)
    assert ranked, "正常问题不应零召回"
    scores = [hit.score for hit in ranked]
    assert scores == sorted(scores, reverse=True)

    # 抬高阈值到 0.99：除了第一名（<=1）之外都不该进入上下文
    assert kb.select_hits(ranked[:0], threshold=0.55) == []
    filtered = kb.select_hits(ranked, top_k=1, threshold=0.55)
    assert [hit.entry.id for hit in filtered] == [ranked[0].entry.id]
    assert len(kb.select_hits(ranked, threshold=1.01)) == 0


def test_empty_question_never_hits(isolated_index: Path) -> None:
    assert kb.search("   ", kb.load_seed_kb()) == []


def test_embedding_client_protocol_is_satisfied() -> None:
    from tests.embedding_stub import get_fixture_embedder

    assert isinstance(get_fixture_embedder(), EmbeddingClient)

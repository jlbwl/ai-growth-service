"""离线 embedding 桩：读取一份固定向量夹具，测试/离线评测不连外网。

夹具 `tests/data/embeddings.npz` 由真实 Qwen `text-embedding-v3` 生成，
键是「送进 embedding 的原文」的 sha1，值是该文本的 1024 维向量。
重新生成（需要 .env 里的 DASHSCOPE_API_KEY，会调用一次外网）：

    python -m tests.embedding_stub --build

夹具缺失或遇到未收录文本时，退化为"字符二元组哈希向量"：
确定性、不连网，只用于让链路跑通，不代表真实语义质量。
"""

from __future__ import annotations

import hashlib
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np

FIXTURE_PATH = Path(__file__).resolve().parent / "data" / "embeddings.npz"
DEFAULT_DIM = 1024


def _key(text: str) -> str:
    # 仅作夹具字典键，不用于安全场景
    return hashlib.sha1(text.encode("utf-8")).hexdigest()  # noqa: S324


def _fallback(text: str) -> np.ndarray:
    """未收录文本：字符二元组哈希到固定维度（确定性、不联网）。"""
    vector = np.zeros(DEFAULT_DIM, dtype="float32")
    compact = re.sub(r"\s+", "", text or "")
    for index in range(max(len(compact) - 1, 1)):
        gram = compact[index : index + 2] or compact
        slot = int(hashlib.md5(gram.encode("utf-8")).hexdigest()[:8], 16) % DEFAULT_DIM  # noqa: S324
        vector[slot] += 1.0
    return vector


class FixtureEmbedder:
    """预计算向量夹具；接口与 DashScopeEmbeddingClient 一致，可直接注入。"""

    name = "fixture-text-embedding-v3"

    def __init__(self, path: Path | None = None) -> None:
        target = path or FIXTURE_PATH
        if not target.is_file():
            raise FileNotFoundError(
                f"embedding 夹具不存在：{target}（python -m tests.embedding_stub --build）"
            )
        with np.load(target) as raw:
            self._vectors: Dict[str, np.ndarray] = {key: raw[key] for key in raw.files}
        self.dim = int(next(iter(self._vectors.values())).shape[0]) if self._vectors else DEFAULT_DIM

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        vectors: List[List[float]] = []
        for text in texts:
            vector = self._vectors.get(_key(text))
            if vector is None:
                vector = _fallback(text)
            vectors.append([float(x) for x in vector])
        return vectors


def fixture_texts() -> List[str]:
    """需要进夹具的全部文本：知识条目（向量化原文）+ 题集/测试里会问到的问题。"""
    from app.services import kb, kb_index

    texts: List[str] = [kb_index.entry_text(entry) for entry in kb.load_seed_kb().entries]
    data_dir = Path(__file__).resolve().parent / "data"
    for name in ("qa_normal.jsonl", "qa_out_of_scope.jsonl", "qa_injection.jsonl"):
        for line in (data_dir / name).read_text(encoding="utf-8").splitlines():
            if line.strip():
                texts.append(__import__("json").loads(line)["q"])
    # 测试里零散出现的问题：_post / question= / 企微 _text_item / _ask 的字面量，
    # 保证夹具覆盖到，否则未收录文本会退化成哈希向量、把召回测试带偏。
    tests_dir = Path(__file__).resolve().parent
    patterns = (
        re.compile(r'(?:_post\(client,\s*|question=)"([^"\n]{2,80})"'),
        re.compile(r'_text_item\([^,]+,\s*"([^"\n]{2,80})"'),
        re.compile(r'_ask\(\s*db_session,\s*"([^"\n]{2,80})"'),
    )
    for path in sorted(tests_dir.glob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        for pattern in patterns:
            texts.extend(pattern.findall(source))
    extras = [
        "团队人数有限制吗",
        "领不到单怎么办",
        "我的账号被封了",
        "超过三天没交单会怎样",
        "怎么修改收款信息",
        "入驻需要什么条件",
        "做单有什么要求",
        "审核失败还能再交吗",
    ]
    texts.extend(extras)
    # 去重且保持稳定顺序
    return list(dict.fromkeys(texts))


@lru_cache(maxsize=1)
def get_fixture_embedder() -> FixtureEmbedder:
    """进程内复用同一份夹具，避免每个用例都重新读 npz。"""
    return FixtureEmbedder()


def build(path: Path | None = None) -> Path:
    """用真实 Qwen embedding 生成夹具（需要网络与 DASHSCOPE_API_KEY）。"""
    from app.services.embeddings import DashScopeEmbeddingClient

    target = path or FIXTURE_PATH
    texts = fixture_texts()
    vectors = DashScopeEmbeddingClient().embed(texts)
    if len(vectors) != len(texts):
        raise SystemExit("embedding 返回条数与文本数不符")
    target.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        target,
        **{
            _key(text): np.asarray(vector, dtype="float32")
            for text, vector in zip(texts, vectors, strict=True)
        },
    )
    return target


if __name__ == "__main__":
    if "--build" not in sys.argv:
        raise SystemExit("用法：python -m tests.embedding_stub --build")
    written = build()
    print(f"已写入 {written}（{written.stat().st_size / 1024:.0f} KB）")

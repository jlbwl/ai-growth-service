"""知识库：加载 + 向量检索（Qwen Embedding + FAISS，索引实现见 `kb_index.py`）。

知识库的**线上来源是数据库**（草稿 + 发布快照，见 app/services/kb_store.py）；
`app/knowledge/kb_v1.json` 是**自动生成的种子 + 可查阅窗口**（见 app/services/kb_export.py），
只在空库时灌一次种子：改内容走 promo 管理端「AI 答疑知识库」并点发布，不需要改代码/重启；
发布成功后脚本会自动重新导出该文件，手改它不会生效。

检索链路（三层，职责分开）：
1. `rank()` → `kb_index.rank_candidates()`：问题走 Qwen Embedding，在 FAISS 里做余弦 top-N；
2. `select_hits()`：应用相似度阈值（默认 `KB_VECTOR_MIN_SCORE=0.6`）与 `TOP_K=3`；
   低于阈值的条目**不会进入 Prompt**，直接按"未命中"走两级兜底/转人工；
3. `direct_answer_entry()`：单条高置信命中 + 领域白名单 + 问题无多义信号时直出正文。

embedding 不可用（超时/鉴权/响应异常）由 `kb_index` 抛 `EmbeddingError`，
`ai_chat` 捕获后按"未命中"处理并转人工，绝不向上冒成 500。

条目结构：id / title / body / domains / keywords / source。
- 向量化文本 = 标题 + 正文 + 关键词（见 `kb_index.entry_text`）；
- source 记录条目来自哪份文档的哪一节，便于运营复核口径。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

KB_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "kb_v1.json"

TOP_K = 3
# 先取 N 个候选再按阈值过滤：候选里保留低于阈值的分数，供 trace.top_score
# 与"第一次未命中时复述标题"的澄清话术使用（见 ai_chat）。
CANDIDATE_K = 10
# 澄清提示的最低余弦相似度：低于检索门槛仍可能"大概像"，但不足以交给模型。
CLARIFY_HINT_MIN_SCORE = 0.5
# 上下文相对分数带：除绝对阈值外，低于最高分 85% 的候选也不进 Prompt。
# 语义检索会稳定返回一批 0.55~0.6 的"沾边"条目（如审核问题里混入 D0–D7 总览），
# 它们会把别条目的数字/清单带进上下文，导致数字白名单放宽、max_tokens 被误判为清单题。
# 66 条评测集实测：0.85 保住 recall 66/66，同时仍保留 27/66 的多条目上下文。
CONTEXT_SCORE_RATIO = 0.85


@dataclass(frozen=True)
class KbEntry:
    id: str
    title: str
    body: str
    domains: Tuple[str, ...]
    keywords: Tuple[str, ...]
    source: str


@dataclass(frozen=True)
class Hit:
    entry: KbEntry
    score: float


@dataclass(frozen=True)
class KnowledgeBase:
    version: str
    updated_at: str
    entries: Tuple[KbEntry, ...]

    def get(self, entry_id: str) -> KbEntry | None:
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        return None


def _build(raw: dict) -> KnowledgeBase:
    # meta 是导出脚本写的「自动生成，请勿手改」说明；种子读取只认它来兜底版本/日期，
    # 其余字段照旧，保证旧文件（没有 meta）与新导出文件都能当种子。
    meta = raw.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    entries: List[KbEntry] = []
    for item in raw.get("entries") or []:
        entries.append(
            KbEntry(
                id=str(item["id"]),
                title=str(item.get("title") or ""),
                body=str(item.get("body") or ""),
                domains=tuple(str(d) for d in item.get("domains") or ()),
                keywords=tuple(str(k) for k in item.get("keywords") or ()),
                source=str(item.get("source") or ""),
            )
        )
    return KnowledgeBase(
        version=str(raw.get("version") or meta.get("kbVersion") or "unknown"),
        updated_at=str(raw.get("updatedAt") or (str(meta.get("exportedAt") or "")[:10])),
        entries=tuple(entries),
    )


@lru_cache(maxsize=1)
def load_seed_kb(path: str | None = None) -> KnowledgeBase:
    """读取种子文件（仅用于初始化数据库与内容回归测试，不是线上答疑来源）。"""
    target = Path(path) if path else KB_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    return _build(raw)


def load_kb(path: str | None = None) -> KnowledgeBase:
    """兼容旧调用：等价于读取种子文件。

    线上答疑请用 `kb_store.load_published(db)`，它读的是最新已发布快照。
    """
    return load_seed_kb(path)


def clear_cache() -> None:
    """测试用：改过知识库种子文件后重新加载（同时清掉向量索引缓存）。"""
    from app.services import kb_index

    load_seed_kb.cache_clear()
    kb_index.reset_cache()


def rank(question: str, kb_data: KnowledgeBase | None = None) -> List[Hit]:
    """向量召回 top-N 候选（按余弦降序，可能包含低于阈值的弱相关条目）。

    embedding 不可用时抛 `EmbeddingError`，由调用方决定降级话术。
    """
    from app.services import kb_index

    if not (question or "").strip():
        return []
    return kb_index.rank_candidates(
        kb_data or load_kb(), question, candidates=CANDIDATE_K
    )


def select_hits(
    scored: Sequence[Hit], top_k: int = TOP_K, threshold: float | None = None
) -> List[Hit]:
    """按余弦阈值 + 相对分数带 + top-k 过滤：低于门槛的条目绝不进入上下文。"""
    if not scored:
        return []
    if threshold is None:
        from app.core.config import get_settings

        threshold = float(get_settings().kb_vector_min_score)
    limit = max(float(threshold), scored[0].score * CONTEXT_SCORE_RATIO)
    return [hit for hit in scored if hit.score >= limit][:top_k]


def search(
    question: str, kb_data: KnowledgeBase | None = None, top_k: int = TOP_K
) -> List[Hit]:
    """返回高于相似度阈值的命中条目；没有可靠命中时返回空列表。"""
    return select_hits(rank(question, kb_data), top_k=top_k)


# ---------------------------------------------------------------- 清单/流程类识别
# 这类问题的答案本身就是一个多步骤清单（如 D0–D7）：max_tokens 与输出长度上限
# 都必须放宽，否则模型会在半句被截断，或者答案过了模型却被"400 字上限"整段替换。
_CHECKLIST_TITLE_WORDS = ("流程", "步骤", "清单", "总览")
_CHECKLIST_NUMBERED = re.compile(r"(?<!\w)D\d(?!\d)|第[一二三四五六七八九十\d]+[步条]")


def is_checklist_entry(entry: KbEntry) -> bool:
    body = entry.body or ""
    if _CHECKLIST_NUMBERED.search(body):
        return True
    # 没有 D0/第 N 步这类显式编号时，退一步看"分号分点 + 依次/流程标题"
    return body.count("；") >= 3 and (
        "依次" in body or any(word in entry.title for word in _CHECKLIST_TITLE_WORDS)
    )


# ---------------------------------------------------------------- 高置信单条直出
# 白名单式判定：只有"自包含、渠道中性、已被运营发布"的领域才允许跳过模型。
# 费用/人工/账号/AI 边界/合规解释类条目一律不直出——它们要么涉及渠道差异，
# 要么容易被多义问题误伤，交给模型结合上下文更稳妥。
DIRECT_ANSWER_DOMAINS = frozenset(
    {"onboard", "register", "submit", "receive", "audit", "reject", "material", "settlement"}
)
# 多义/多意图信号：出现任一个就说明用户可能一次问了不止一件事，不能直出。
_MULTI_INTENT_MARKERS = ("和", "以及", "还有", "同时", "分别", "另外", "顺便", "然后", "或者", "还是")


def direct_answer_entry(
    hits: Sequence[Hit], question: str, min_score: float, max_question_chars: int = 40
) -> KbEntry | None:
    """单条命中且余弦相似度很高、问题无多义信号时，返回可直出的知识条目。

    直出的是**已发布知识库正文原文**（不是硬编码话术），调用方仍须跑输出校验；
    任一条件不满足都返回 None，继续走模型。
    """
    if len(hits) != 1:
        return None
    hit = hits[0]
    if hit.score < min_score:
        return None
    if not (set(hit.entry.domains) & DIRECT_ANSWER_DOMAINS):
        return None
    value = (question or "").strip()
    if len(value) > max_question_chars:
        return None
    if any(marker in value for marker in _MULTI_INTENT_MARKERS):
        return None
    return hit.entry


def retrieved_numbers(hits: Sequence[Hit]) -> set[str]:
    """命中条目里出现过的数字集合：输出后置校验的数值白名单。

    只认阿拉伯数字：模型若把"3 天"写成"三天"，会被关键词黑名单/人工兜底挡住，
    这里不做中文数字归一，避免把"一单"这类量词误判成数字。
    """
    numbers: set[str] = set()
    for hit in hits:
        text = f"{hit.entry.title}{hit.entry.body}"
        numbers.update(re.findall(r"\d+(?:\.\d+)?", text))
    return numbers


def entry_ids(hits: Iterable[Hit]) -> List[str]:
    return [hit.entry.id for hit in hits]

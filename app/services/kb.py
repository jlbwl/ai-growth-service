"""知识库：加载 + 检索（零外部依赖，可在 pytest 里逐条确定性验证）。

为什么不用向量库/BM25 依赖：答疑问题高度集中在入驻流程这一小片语义上，
知识条目只有几十条，中文问题用「关键词命中 + 字符二元组重叠」就足够稳定，
而且**打分可解释**——每条命中都能回指到具体知识条目 id（验收要求可追溯）。
引入 embedding 会多一个外部依赖与一次网络往返，对这类短问句并不划算。

知识库的**线上来源是数据库**（草稿 + 发布快照，见 app/services/kb_store.py）；
`app/knowledge/kb_v1.json` 是**自动生成的种子 + 可查阅窗口**（见 app/services/kb_export.py），
只在空库时灌一次种子：改内容走 promo 管理端「AI 答疑知识库」并点发布，不需要改代码/重启；
发布成功后脚本会自动重新导出该文件，手改它不会生效。

条目结构：id / title / body / domains / keywords / source。
- keywords 是人工维护的领域词，权重最高（避免"审核"这种通用词压过准确条目）；
- title/body 的字符二元组做兜底召回（用户换个说法时仍能命中）；
- source 记录条目来自哪份文档的哪一节，便于运营复核口径。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

KB_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "kb_v1.json"

# 召回门槛：单条 2 字关键词命中即得分 2.0，低于它视为"没有可靠依据"
MIN_SCORE = 2.0
TOP_K = 3
# 进入上下文的分数带：低于最高分 60% 的条目直接丢掉。
# 用 50% 时，只要第一名分很高（例如 6+ 由长关键词命中），后面 3 分级别的弱相关条目
# 也会被拼进 Prompt，模型容易把别条目的步骤/数字套到本问题上（答非所问的来源之一）。
CONTEXT_SCORE_RATIO = 0.6

_PUNCT = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()《》〈〉\[\]【】\-—_~…·|/\\]+")

# 关键词权重：基础 2.0，长度每多一个字 +0.3（上限 +1.5），让更具体的词胜出
_W_KEYWORD = 2.0
_W_KEYWORD_LEN = 0.3
_W_KEYWORD_LEN_CAP = 1.5
_W_BODY_BIGRAM = 1.0
_W_TITLE_BIGRAM = 0.8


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


def normalize(text: str) -> str:
    return _PUNCT.sub("", (text or "").lower())


def bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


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
    """测试用：改过知识库种子文件后重新加载。"""
    load_seed_kb.cache_clear()


def score_entry(question_norm: str, question_bi: set[str], entry: KbEntry) -> float:
    score = 0.0
    for kw in entry.keywords:
        key = normalize(kw)
        if key and key in question_norm:
            extra = min(_W_KEYWORD_LEN * max(0, len(key) - 2), _W_KEYWORD_LEN_CAP)
            score += _W_KEYWORD + extra

    title_norm = normalize(entry.title)
    title_bi = bigrams(title_norm)
    body_bi = bigrams(normalize(entry.body))

    if title_bi:
        # 同样按长度归一：否则"是什么意思"这类通用片段会把所有条目一起抬分
        score += _W_TITLE_BIGRAM * len(question_bi & title_bi) / math.sqrt(len(title_bi))
    if body_bi:
        # 除以 sqrt(长度) 抑制长条目天然占优
        score += _W_BODY_BIGRAM * len(question_bi & body_bi) / math.sqrt(len(body_bi))
    return round(score, 3)


# 口语同义词：客户常说"做单"，知识库里写的是"下单 / 领单 / 交单"，字面一个都不重合，
# 于是"如何做单"这类最典型的问题反而零召回、只能反问。这里只在**检索前**把口语词展开成
# 库里的说法（不改知识库正文、不改评分权重、不影响数字白名单），让同一句话能命中已有条目。
_QUERY_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("做单", ("交单", "下单", "领单")),
    # "团队人数有限制吗" 问的是 kb-register-02（一个团队名一个账号），字面却一个词都不重合
    ("人数", ("几个账号", "多账号")),
    # "领不到单怎么办" 对应 kb-order-01 的"没有单 / 领单"，不展开就零召回
    ("领不到单", ("没有单", "领单")),
    # "账号被封了" 属于登录异常，对应 kb-account-01 的"账号异常"，避免命中注册流程
    ("被封", ("账号异常",)),
    # "超过几天没交单会怎样" 问的是回收站规则（kb-submit-02），库里的说法是"不交单/超时"
    ("没交单", ("不交单", "超时")),
)


def expand_query(question: str) -> str:
    """把口语说法展开成知识库里的用词；没有同义词时原样返回。"""
    value = question or ""
    extra = [
        word
        for slang, words in _QUERY_SYNONYMS
        if slang in value
        for word in words
    ]
    return value + "".join(extra)


def rank(question: str, kb: KnowledgeBase | None = None) -> List[Hit]:
    """全部有分（>0）的条目按分数降序；不抛异常，空问题返回空列表。"""
    kb = kb or load_kb()
    q_norm = normalize(expand_query(question))
    if not q_norm:
        return []
    q_bi = bigrams(q_norm)

    scored: List[Hit] = []
    for entry in kb.entries:
        score = score_entry(q_norm, q_bi, entry)
        if score > 0:
            scored.append(Hit(entry=entry, score=score))
    scored.sort(key=lambda h: (-h.score, h.entry.id))
    return scored


def select_hits(scored: Sequence[Hit], top_k: int = TOP_K) -> List[Hit]:
    """取相对占优的几条：低于绝对门槛或低于最高分 60% 的都丢掉。

    这一步同时决定"拼进 Prompt 的上下文"，所以要偏保守：宁可少给一条，
    也不要把弱相关条目混进去让模型串用规则。
    """
    if not scored:
        return []
    best = scored[0].score
    threshold = max(MIN_SCORE, best * CONTEXT_SCORE_RATIO)
    return [hit for hit in scored if hit.score >= threshold][:top_k]


def search(question: str, kb: KnowledgeBase | None = None, top_k: int = TOP_K) -> List[Hit]:
    """返回按分数降序的命中条目；没有可靠命中时返回空列表。"""
    return select_hits(rank(question, kb), top_k)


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
    """单条命中且匹配度很高、问题无多义信号时，返回可直出的知识条目。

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

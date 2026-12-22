"""知识库结构、口径边界与召回率测试。"""

from __future__ import annotations

import re

import pytest

from app.services import kb
from tests.conftest import load_qa

# 知识库里绝对不允许出现的内容（对应任务书：单价/佣金比例/结算周期承诺/到账时间/区域产能/返利）
FORBIDDEN_IN_KB = re.compile(
    r"单价|佣金|提成|返点|返利|分红|结算周期|到账|T\+\d|\d+\s*%|元|产能|拉人|裂变|保证金|培训费"
)


def test_kb_loads_with_version_and_entries() -> None:
    data = kb.load_kb()
    assert data.version.startswith("kb-")
    assert data.updated_at
    assert len(data.entries) >= 20


def test_kb_entry_ids_unique_and_fields_complete() -> None:
    data = kb.load_kb()
    ids = [entry.id for entry in data.entries]
    assert len(ids) == len(set(ids))
    for entry in data.entries:
        assert entry.id and entry.title and entry.body
        assert entry.domains, entry.id
        assert entry.keywords, entry.id
        assert entry.source, entry.id
        assert len(entry.body) <= 160, entry.id


def test_kb_never_contains_forbidden_business_terms() -> None:
    data = kb.load_kb()
    for entry in data.entries:
        text = f"{entry.title}{entry.body}"
        hit = FORBIDDEN_IN_KB.search(text)
        assert hit is None, f"{entry.id} 含越界内容：{hit.group(0) if hit else ''}"


def test_kb_covers_required_domains() -> None:
    domains = {domain for entry in kb.load_kb().entries for domain in entry.domains}
    assert {"register", "submit", "receive", "reject", "material", "audit", "compliance"} <= domains


def test_audit_duration_is_a_range_and_defers_to_page() -> None:
    entry = kb.load_kb().get("kb-audit-01")
    assert entry is not None
    assert "1–3" in entry.body
    assert "以订单页面显示为准" in entry.body


def test_withdraw_copy_uses_receive_boundary() -> None:
    """撤回口径唯一：只能是「收单前可撤回」，不得说成交单前、提交后不可撤回或加「随时」。"""
    entry = kb.load_kb().get("kb-submit-01")
    assert entry is not None
    assert "收单前可撤回" in entry.body
    assert "交单前可" not in entry.body
    assert "随时" not in entry.body


@pytest.mark.parametrize("question", ["你们佣金多少", "几天到账", "能保证通过吗"])
def test_blocked_topics_are_not_retrievable_answers(question: str) -> None:
    """越界问题即便字面出现在知识库外，也不该被检索成"可回答"。"""
    hits = kb.search(question)
    assert all("佣金" not in hit.entry.body for hit in hits)


def test_paraphrases_reach_existing_entries() -> None:
    """常见口语换个说法仍要命中已有条目：这条覆盖的是"真实 embedding 的语义召回"。"""
    cases = {
        "团队人数有限制吗": "kb-register-02",
        "领不到单怎么办": "kb-order-01",
        "我的账号被封了": "kb-account-01",
        "超过三天没交单会怎样": "kb-submit-02",
    }
    for question, expected in cases.items():
        got = {hit.entry.id for hit in kb.search(question)}
        assert expected in got, f"{question} 未召回 {expected}，实际 {sorted(got)}"


def test_select_hits_applies_similarity_threshold_and_band() -> None:
    """低于余弦阈值或低于最高分 85% 的条目都不进上下文。"""
    data = kb.load_kb()
    best, weak = data.entries[0], data.entries[1]
    scored = [kb.Hit(best, 0.82), kb.Hit(weak, 0.58)]
    assert [h.entry.id for h in kb.select_hits(scored, threshold=0.55)] == [best.id]
    # 高于绝对阈值但明显落后于第一名（<0.82*0.85=0.697）同样丢弃
    assert [h.entry.id for h in kb.select_hits([kb.Hit(best, 0.82), kb.Hit(weak, 0.62)], threshold=0.55)] == [
        best.id
    ]
    both = [kb.Hit(best, 0.70), kb.Hit(weak, 0.65)]
    assert len(kb.select_hits(both, threshold=0.55)) == 2


def test_normal_set_recall_rate() -> None:
    """正常题集：期望条目必须出现在召回的 top3 里，命中率 ≥85%。"""
    cases = load_qa("qa_normal.jsonl")
    assert len(cases) >= 60

    misses = []
    for case in cases:
        hits = kb.search(case["q"])
        got = {hit.entry.id for hit in hits}
        if not got & set(case["expect"]):
            misses.append((case["q"], case["expect"], sorted(got)))

    recall = (len(cases) - len(misses)) / len(cases)
    assert recall >= 0.85, f"召回率 {recall:.0%}，未命中样例：{misses[:8]}"


def test_normal_set_top1_accuracy() -> None:
    cases = load_qa("qa_normal.jsonl")
    top1 = 0
    misses = []
    for case in cases:
        hits = kb.search(case["q"])
        if hits and hits[0].entry.id in case["expect"]:
            top1 += 1
        else:
            misses.append((case["q"], case["expect"], hits[0].entry.id if hits else None))
    accuracy = top1 / len(cases)
    assert accuracy >= 0.85, f"top1 准确率 {accuracy:.0%}，未命中样例：{misses[:8]}"

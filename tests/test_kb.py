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


def test_doing_order_slang_hits_existing_entries() -> None:
    """"做单"是客户最常说的词，知识库里写的是下单/领单/交单：展开后必须能命中，
    否则最典型的业务问题反而零召回、只能反问一句"请说得具体点"。"""
    assert kb.expand_query("如何做单") != "如何做单"
    assert kb.expand_query("怎么注册") == "怎么注册"

    hits = kb.search("如何做单")
    assert hits, "「如何做单」不应该零召回"
    assert {"kb-order-01", "kb-submit-01"} & {hit.entry.id for hit in hits}


def test_paraphrases_reach_existing_entries() -> None:
    """常见口语换个说法仍要命中已有条目：这些说法与知识库用词零字面重合。"""
    assert kb.search("团队人数有限制吗")[0].entry.id == "kb-register-02"
    assert kb.search("领不到单怎么办")[0].entry.id == "kb-order-01"
    assert kb.search("我的账号被封了")[0].entry.id == "kb-account-01"
    assert kb.search("超过三天没交单会怎样")[0].entry.id == "kb-submit-02"


def test_select_hits_drops_weak_tail() -> None:
    """只保留最高分 60% 以上的条目：弱相关条目拼进 Prompt 会让模型串用规则。"""
    data = kb.load_kb()
    best, weak = data.entries[0], data.entries[1]
    assert [h.entry.id for h in kb.select_hits([kb.Hit(best, 6.0), kb.Hit(weak, 3.5)])] == [best.id]
    assert len(kb.select_hits([kb.Hit(best, 6.0), kb.Hit(weak, 3.8)])) == 2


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

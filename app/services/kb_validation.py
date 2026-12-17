"""知识库输入侧硬校验：编辑/发布两道闸门共用同一套规则。

为什么要拦在**输入侧**而不是只靠输出校验：
- 输出侧的数字白名单只能挡住"模型编数字"，挡不住知识库自己写入"佣金/结算周期/产能"
  这类越界口径——一旦写进知识库，模型照抄就是对外承诺；
- 管理端编辑是人工入口，必须在保存与发布时都硬拦（保存拦住一半，避免脏草稿被误发布）。

规则只针对**对外承诺性内容**：金额、比例、佣金、结算/到账时效、产能与收益承诺、
外部联系方式与费用类表述；流程事实（如"3 天未交单进回收站""1–3 个工作日审核"）允许保留。
"""

from __future__ import annotations

import re
from typing import Iterable, List, Sequence

TITLE_MAX = 80
BODY_MAX = 300
SOURCE_MAX = 200
DOMAIN_MAX = 8
DOMAIN_LEN_MAX = 24
KEYWORD_MAX = 16
KEYWORD_LEN_MAX = 24
ENTRY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")

# (类别, 规则, 对外提示)。顺序即命中优先级。
FORBIDDEN_RULES: Sequence[tuple[str, re.Pattern[str], str]] = (
    (
        "commission",
        re.compile(r"佣金|提成|返点|抽佣|抽成|分成|分红|返利|单价"),
        "不得出现佣金/分成/单价等收入口径",
    ),
    (
        "payout_time",
        re.compile(
            r"到账|到帐|结算周期|日结|周结|月结|T\+\d|t\+\d|打款时间|结账时间|结算时间.{0,6}\d"
        ),
        "不得出现结算周期/到账时效承诺",
    ),
    (
        "income_promise",
        re.compile(r"包赚|稳赚|保底|保证通过|包过|必过|百分百|100%|回本|躺赚|日入|月入|收益承诺"),
        "不得出现收益/通过率承诺",
    ),
    (
        "capacity",
        re.compile(r"产能|派多少单|能做\s*\d+|一天.{0,6}\d+.{0,2}单|日均.{0,4}\d+|单量承诺"),
        "不得出现区域/团队产能承诺",
    ),
    (
        "money",
        re.compile(r"\d+(?:\.\d+)?\s*%|￥|¥|人民币|RMB|元/单"),
        "不得出现金额或比例",
    ),
    (
        "fee",
        re.compile(r"保证金|培训费|加盟费|入驻费|押金|垫资|垫付|服务费"),
        "不得出现费用/垫资类表述",
    ),
    (
        "referral",
        re.compile(r"拉人|拉新|裂变|返佣|人头费|分销"),
        "不得出现拉人/返利/分销类表述",
    ),
    (
        "external_link",
        re.compile(r"https?://|www\.|二维码|扫码|微信号|加微信|QQ群|QQ号", re.IGNORECASE),
        "不得出现外部链接/二维码/联系方式",
    ),
    (
        "withdraw_copy",
        re.compile(r"交单前可(随时)?撤回|提交后不(可|能)撤回|随时撤回|随时可撤回"),
        "撤回口径只能是「收单前可撤回」（不加「随时」）",
    ),
)


def _check_text(text: str, errors: List[str], label: str) -> None:
    for category, pattern, message in FORBIDDEN_RULES:
        hit = pattern.search(text)
        if hit:
            errors.append(f"{label}命中禁写规则[{category}]：{hit.group(0)}（{message}）")


def _check_str_list(
    values: Iterable[str], errors: List[str], label: str, max_items: int, max_len: int
) -> None:
    items = list(values)
    if not items:
        errors.append(f"{label}不能为空")
        return
    if len(items) > max_items:
        errors.append(f"{label}最多 {max_items} 项")
    for item in items:
        text = str(item).strip()
        if not text:
            errors.append(f"{label}不能包含空值")
        elif len(text) > max_len:
            errors.append(f"{label}单项最多 {max_len} 字符：{text[:max_len]}…")


def validate_entry(
    *,
    entry_id: str,
    title: str,
    body: str,
    domains: Iterable[str],
    keywords: Iterable[str],
    source: str,
) -> List[str]:
    """返回错误列表；空列表表示可保存/可发布。"""
    errors: List[str] = []
    if not ENTRY_ID_PATTERN.match(entry_id or ""):
        errors.append(f"条目 id 不合法：{entry_id!r}（小写字母/数字/短横线，2–48 位）")
    if not (title or "").strip():
        errors.append("标题不能为空")
    elif len(title) > TITLE_MAX:
        errors.append(f"标题最多 {TITLE_MAX} 字符")
    if not (body or "").strip():
        errors.append("正文不能为空")
    elif len(body) > BODY_MAX:
        errors.append(f"正文最多 {BODY_MAX} 字符")
    if not (source or "").strip():
        errors.append("来源不能为空")
    elif len(source) > SOURCE_MAX:
        errors.append(f"来源最多 {SOURCE_MAX} 字符")

    _check_str_list(domains, errors, "领域", DOMAIN_MAX, DOMAIN_LEN_MAX)
    _check_str_list(keywords, errors, "关键词", KEYWORD_MAX, KEYWORD_LEN_MAX)

    _check_text(title, errors, "标题")
    _check_text(body, errors, "正文")
    return errors


def validate_publish(entries: Sequence[dict]) -> List[str]:
    """发布前整体校验：逐条规则 + id 唯一 + 至少一条启用。"""
    errors: List[str] = []
    enabled = [entry for entry in entries if entry.get("enabled")]
    if not enabled:
        errors.append("没有启用的知识条目，不能发布")
        return errors

    seen: set[str] = set()
    for entry in enabled:
        entry_id = str(entry.get("id") or "")
        if entry_id in seen:
            errors.append(f"条目 id 重复：{entry_id}")
        seen.add(entry_id)
        for message in validate_entry(
            entry_id=entry_id,
            title=str(entry.get("title") or ""),
            body=str(entry.get("body") or ""),
            domains=entry.get("domains") or (),
            keywords=entry.get("keywords") or (),
            source=str(entry.get("source") or ""),
        ):
            errors.append(f"[{entry_id}] {message}")
    return errors

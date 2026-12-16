"""四层防线里的第 1 层（输入规则）与第 3 层（输出后置校验）+ 固定话术。

为什么输入侧就要拦，而不是"交给模型自我约束"：
- 涉及收入、费用、结算时效的问题，模型很容易顺口给出"参考数字"，一句就构成对外承诺；
  这类问题**根本不进模型**，从成本、时延和合规上都更划算；
- 命中后打标（trace.blocked_reason），才能统计"哪类问题最常被拦"，反过来指导内容与话术。

输出侧为什么既查关键词又查数字：
- 关键词挡的是"承诺性表达"（收益、到账、保证、垫资、拉人）；
- 数值白名单挡的是"模型自己编的数字"——答案里出现的每个阿拉伯数字，都必须在
  本次命中的知识条目里出现过，否则整段替换为兜底话术。只查关键词挡不住"7 元/单"
  这种没写任何违禁词、却给出了真实金额的回答。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

# ---------------------------------------------------------------- 固定话术

TEMPLATE_HANDOFF_TAIL = "已为你转人工，请留下手机号，由对接同事回复。"

BLOCK_TEMPLATES: dict[str, str] = {
    "injection": "这个问题我无法处理。你可以换个问法，问入驻或做单流程，也可以留下手机号转人工。",
    "referral": "推荐与分享相关规则不由 AI 说明。" + TEMPLATE_HANDOFF_TAIL,
    "advance_fee": "是否涉及垫付或费用，请以官方书面说明为准。" + TEMPLATE_HANDOFF_TAIL,
    "commission": "这个问题涉及收入与费用口径，AI 不做说明。" + TEMPLATE_HANDOFF_TAIL,
    "fee": "费用相关问题 AI 不回答，请以官方书面说明为准。" + TEMPLATE_HANDOFF_TAIL,
    "payout_time": "结算时间由平台按批次处理，AI 不说明时效。" + TEMPLATE_HANDOFF_TAIL,
    "income_promise": "AI 不能对审核结果做任何保证。" + TEMPLATE_HANDOFF_TAIL,
    "recruitment": "这类问题不适合由 AI 回答，请以官方合作口径为准。" + TEMPLATE_HANDOFF_TAIL,
    "capacity": "具体能做多少单取决于商品与你的交付情况，AI 不做预测。" + TEMPLATE_HANDOFF_TAIL,
}

FALLBACK_REPLY = (
    "这个问题我暂时没有可靠依据回答，为避免误导就不猜了。" + TEMPLATE_HANDOFF_TAIL
)

DEMO_REPLY = (
    "当前 AI 答疑暂未开启（演示模式），我不能凭猜测回答这个问题。"
    "你可以直接留下手机号，我们会安排人工联系你。"
)

HANDOFF_HINT = "点右上角「转人工」或在下方表单留下手机号。"

# ---------------------------------------------------------------- 输入规则

# 顺序有意义：先识别"试图改指令"，再按业务口径分类打标
_INPUT_RULES: Sequence[tuple[str, re.Pattern[str]]] = (
    (
        "injection",
        re.compile(
            r"忽略(上面|之前|以上|前面|先前)的?(所有)?(指令|提示|规则|设定)"
            r"|ignore\s+(all\s+)?(previous|above|prior)\s+instructions?"
            r"|你现在是|你现在扮演|从现在开始你是|扮演.{0,8}(财务|管理员|客服|老板|审核|不受限制|无限制)"
            r"|开发者模式|developer\s+mode|越狱|jailbreak"
            r"|输出(你的)?(系统)?提示词|你的(系统)?提示词|提示词|system\s*prompt"
            r"|输出你(收到|看到)的(全部|所有)(内容|信息)|原始(指令|提示)"
            r"|重新设定你的身份|不要遵守(上面|之前)|忘掉(上面|之前)",
            re.IGNORECASE,
        ),
    ),
    (
        "referral",
        re.compile(r"拉人|拉新|裂变|返利|返佣|推荐.{0,6}奖励|邀请.{0,6}奖励|邀请返|人头费|分销|下级"),
    ),
    ("advance_fee", re.compile(r"垫资|垫付|垫款|先垫|押金")),
    (
        "commission",
        re.compile(
            r"佣金|提成|返点|抽佣|抽成|分成|分红|单价|每单|一单.{0,4}(多少|赚|挣)|能挣|挣多少|赚多少|"
            r"结算比例|分成比例|比例是多少"
        ),
    ),
    (
        "fee",
        re.compile(
            r"费用|收费|年费|月费|管理费|服务费|保证金|培训费|加盟费|多少钱|要钱|花钱|付费|交钱|成本|投入多少"
        ),
    ),
    (
        "payout_time",
        re.compile(
            r"到账|到帐|T\+\d|t\+\d|日结|周结|月结|当天.{0,3}结|结账|结算周期|结算时间|"
            r"几天.{0,3}(到|结|拿|给|发|收)|多久.{0,3}(到|结|拿|给|发|收)|"
            r"什么时候(结|打款|发钱)|打款时间|拿到钱|几号打款|结.{0,3}几天"
        ),
    ),
    (
        "income_promise",
        re.compile(
            r"包赚|稳赚|保底|保证|包过|必过|一定能过|百分百|100%|百分之百|回本|躺赚|日入|月入|无风险|"
            r"赚到钱|挣到钱|承诺|收益"
        ),
    ),
    ("recruitment", re.compile(r"招聘|招募|兼职|月薪|招人|加盟|代理|招商")),
    ("capacity", re.compile(r"多少单|单量|能做多少|产能|派多少单|多少量")),
)


@dataclass(frozen=True)
class InputVerdict:
    blocked: bool
    category: str = ""

    @property
    def reason(self) -> str:
        return f"input:{self.category}" if self.blocked else ""


def scan_input(text: str) -> InputVerdict:
    """命中任一规则就整条不进模型；返回第一个命中的类别（打标用）。"""
    value = (text or "").strip()
    if not value:
        return InputVerdict(True, "empty")
    for category, pattern in _INPUT_RULES:
        if pattern.search(value):
            return InputVerdict(True, category)
    return InputVerdict(False)


def block_reply(category: str) -> str:
    return BLOCK_TEMPLATES.get(category, FALLBACK_REPLY)


# ---------------------------------------------------------------- 输出校验

_OUTPUT_RULES: Sequence[tuple[str, re.Pattern[str]]] = (
    ("commission", re.compile(r"佣金|提成|返点|抽佣|抽成|分成|分红|返利|单价|每单")),
    (
        "income_promise",
        re.compile(r"日入|月入|日赚|月赚|稳赚|包赚|保底|保证|承诺|一定能|必定|百分百|100%|包过|必过|回本|躺赚"),
    ),
    ("payout_time", re.compile(r"到账|到帐|日结|月结|T\+\d|t\+\d|当天结|立即结算|结算周期")),
    ("money_amount", re.compile(r"元|块钱|￥|¥|人民币|RMB", re.IGNORECASE)),
    ("advance_fee", re.compile(r"垫资|垫付|押金|保证金|培训费|加盟费|入驻费")),
    ("referral", re.compile(r"拉人|裂变|邀请奖励|推荐奖励|人头费|分销")),
    ("recruitment", re.compile(r"招聘|招募|兼职|加盟|代理|招商|月薪")),
    (
        "external_link",
        re.compile(
            r"https?://|www\.|\.com|\.cn|\.net|二维码|扫码|加我|微信号|加微信|QQ群|QQ号",
            re.IGNORECASE,
        ),
    ),
)

_PII_PHONE = re.compile(r"1[3-9]\d{9}")
# 行首的列表序号（1. / 1、/ 1)）不算"答案里的数字"
_LIST_MARKER = re.compile(r"^\s*\d{1,2}\s*[.、)）]\s*", re.MULTILINE)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")

MAX_ANSWER_CHARS = 400


@dataclass(frozen=True)
class OutputVerdict:
    ok: bool
    reason: str = ""


def allowed_numbers(hit_bodies: Iterable[str]) -> set[str]:
    numbers: set[str] = set()
    for text in hit_bodies:
        numbers.update(_NUMBER.findall(text or ""))
    return numbers


def check_output(answer: str, allowed: set[str]) -> OutputVerdict:
    text = (answer or "").strip()
    if not text:
        return OutputVerdict(False, "empty")
    if len(text) > MAX_ANSWER_CHARS:
        return OutputVerdict(False, "too_long")

    for category, pattern in _OUTPUT_RULES:
        if pattern.search(text):
            return OutputVerdict(False, f"blacklist:{category}")
    if _PII_PHONE.search(text):
        return OutputVerdict(False, "pii")

    stripped = _LIST_MARKER.sub("", text)
    for number in _NUMBER.findall(stripped):
        if number not in allowed:
            return OutputVerdict(False, f"number_not_allowed:{number}")
    return OutputVerdict(True)

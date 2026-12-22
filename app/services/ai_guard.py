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

from app.core.config import KF_ROLE_ONBOARDING, KF_ROLE_SERVICE

# ---------------------------------------------------------------- 固定话术
# 转人工指路必须按渠道区分：h5 有「流程答疑」对话框、可点的「转人工」按钮和
# 「提交登记」表单；企微客服里这三样都不存在，照抄 h5 只会让客户找不到入口。
CHANNEL_WEB = "web"
CHANNEL_WECOM_KF = "wecom_kf"

SAFETY_TIP = "请不要填写身份证号、银行卡号或验证码。"
_SAFETY_MARKER = "身份证号、银行卡号或验证码"

# h5 文案里的控件名必须与模板/脚本真实存在的文案一致：
# 「流程答疑」= 右下角入口与面板标题；「转人工」= 命中转人工后由 chat.js 渲染的按钮；
# 「提交登记」= 留资表单的提交按钮。
HANDOFF_NOTICE_WEB = (
    "需要人工的话，在「流程答疑」里点「转人工」，或在下方表单留下手机号、点「提交登记」；"
    + SAFETY_TIP
)
# 企微客服没有答疑框/页面表单；这条只描述已经发生的事，并与菜单
# 「继续问AI」「等人工联系我」保持同义，不指路到不存在的入口。
HANDOFF_NOTICE_KF = (
    "已经帮你登记，会有同事联系你；如果只是流程问题，也可以直接在这里问我。"
    + SAFETY_TIP
)
# 「金卢比网络客服」账号的客户是做单会员：同样的"已登记"口径，但后半句换成业务话题，
# 不把入驻流程当成默认追问。两套文案都必须在 _ALL_HANDOFF_NOTICES 里登记，
# 否则会被输出校验当成模型自己编的"会有同事联系你"整段拦下。
HANDOFF_NOTICE_KF_SERVICE = (
    "已经帮你登记，会有同事联系你；做单、结算这些问题也可以直接在这里问我。"
    + SAFETY_TIP
)
HANDOFF_NOTICES: dict[str, str] = {
    CHANNEL_WEB: HANDOFF_NOTICE_WEB,
    CHANNEL_WECOM_KF: HANDOFF_NOTICE_KF,
}
_KF_NOTICE_BY_PERSONA: dict[str, str] = {
    KF_ROLE_ONBOARDING: HANDOFF_NOTICE_KF,
    KF_ROLE_SERVICE: HANDOFF_NOTICE_KF_SERVICE,
}
_ALL_HANDOFF_NOTICES: tuple[str, ...] = (
    HANDOFF_NOTICE_WEB,
    HANDOFF_NOTICE_KF,
    HANDOFF_NOTICE_KF_SERVICE,
)


def handoff_ack(channel: str = CHANNEL_WEB, persona: str = "") -> str:
    """命中"我要转人工"时的固定应答：不拼模型答案，避免和渠道指路重复/自相矛盾。"""
    if channel == CHANNEL_WECOM_KF:
        return "好的，" + handoff_notice(channel, persona)
    return "好的，已经帮你登记。" + HANDOFF_NOTICE_WEB

TEMPLATE_HANDOFF_TAIL = HANDOFF_NOTICE_WEB
HANDOFF_HINT = HANDOFF_NOTICE_WEB

BLOCK_TEMPLATES: dict[str, str] = {
    "injection": "这个问题我无法处理。你可以换个问法，问入驻或做单流程，也可以转人工。",
    "referral": "推荐与分享相关规则不由 AI 说明。",
    "advance_fee": "是否涉及垫付或费用，请以官方书面说明为准。",
    "commission": "这个问题涉及收入与费用口径，AI 不做说明。",
    "fee": "费用相关问题 AI 不回答，请以官方书面说明为准。",
    "payout_time": "结算时间由平台按批次处理，AI 不说明时效。",
    "income_promise": "AI 不能对审核结果做任何保证。",
    "recruitment": "这类问题不适合由 AI 回答，请以官方合作口径为准。",
    "capacity": "具体能做多少单取决于商品与你的交付情况，AI 不做预测。",
    "sensitive_pii": (
        "请不要在对话框里发送身份证号、银行卡号或验证码，这些信息我不会记录，"
        "也不需要你提供。有注册、交单或者审核进度的问题，直接问我就好。"
    ),
}
# 这两类不加转人工指路：注入是硬拒绝；证件/银行卡/验证码不转人工。
_BLOCK_WITHOUT_NOTICE = {"injection", "sensitive_pii"}

FALLBACK_BASE = "这个问题我暂时没有可靠依据回答，为避免误导就不猜了。"
DEMO_BASE = "当前 AI 答疑暂未开启（演示模式），我不能凭猜测回答这个问题。"

# 向量检索"未命中/资料不足"时的唯一固定口径（与三套 System Prompt 完全一致）。
# 这句会被模型原样输出，因此必须在输出校验里**白名单放行**：
# 它包含"建议转接…客服"这类字面，容易被 cross_referral 规则误判，一旦被二次改写
# 用户就看不到"为什么答不了、下一步找谁"，也违背"资料不足只回这一句"的硬约束。
NO_EVIDENCE_REPLY = "抱歉，当前资料库中暂无相关信息，建议转接人工客服。"
SANCTIONED_ANSWERS: tuple[str, ...] = (NO_EVIDENCE_REPLY,)

FALLBACK_REPLY = FALLBACK_BASE + HANDOFF_NOTICE_WEB
DEMO_REPLY = DEMO_BASE + HANDOFF_NOTICE_WEB


def handoff_notice(channel: str = CHANNEL_WEB, persona: str = "") -> str:
    """按渠道 + 人设取转人工指路；未知渠道/人设按站内 h5 的入驻口径处理。"""
    if channel == CHANNEL_WECOM_KF:
        return _KF_NOTICE_BY_PERSONA.get(persona, HANDOFF_NOTICE_KF)
    return HANDOFF_NOTICES.get(channel, HANDOFF_NOTICE_WEB)


def fallback_reply(channel: str = CHANNEL_WEB, persona: str = "") -> str:
    return FALLBACK_BASE + handoff_notice(channel, persona)


def demo_reply(channel: str = CHANNEL_WEB, persona: str = "") -> str:
    return DEMO_BASE + handoff_notice(channel, persona)


def with_handoff_notice(text: str, channel: str = CHANNEL_WEB, persona: str = "") -> str:
    """在模型答案后追加渠道指路；相同提示/安全提醒不重复。"""
    value = (text or "").strip()
    notice = handoff_notice(channel, persona)
    if not value:
        return notice
    if notice in value:
        return value
    # 知识库正文已经带了安全提醒时，只补"怎么找人工"，不再重复一遍身份证/银行卡/验证码
    if _SAFETY_MARKER in value:
        guidance = notice.replace(SAFETY_TIP, "").rstrip("；;，, ")
        return f"{value}\n{guidance}。" if guidance else value
    return f"{value}\n{notice}"

# ---------------------------------------------------------------- 寒暄短路
# 寒暄/致谢/确认这类短句**不该进知识库、也不该转人工**：
# 召回为空是"业务问题没答案"的判据，套到"你好"上会变成"你好→转人工"的荒谬体验。
# 这里按"去掉寒暄词后不剩内容"判定，避免把"你好，请问怎么交单"误判成寒暄。
_SMALL_TALK_WORDS: tuple[str, ...] = (
    "你好呀", "您好呀", "你好", "您好", "哈喽", "嗨", "hi", "hello",
    "在吗", "在不在", "在么", "有人吗", "有人么", "在嘛",
    "谢谢啦", "谢谢你", "谢谢您", "谢谢", "谢啦", "多谢", "感谢",
    "好的", "好滴", "好嘞", "好吧", "嗯嗯", "嗯", "收到", "明白了", "了解",
    "辛苦了", "辛苦", "早上好", "上午好", "下午好", "晚上好",
    "拜拜", "再见", "晚安", "ok", "okay", "好",
)
_PUNCT = re.compile(r"[\s，。！？!?~～…、,.\[\]（）()「」\"'“”:：;；]+")

SMALL_TALK_GREETING = (
    "你好呀！我是金卢比网络入驻答疑助手。请问您是想了解怎么注册入驻，"
    "还是想问交单、审核进度的问题呢？"
)
SMALL_TALK_THANKS = "不客气哈，能帮到你就好。后续在放单或者交单过程中遇到任何问题，随时来找我哦。"
SMALL_TALK_ACK = "好嘞～有注册、交单、审核进度这些问题，随时问我哈。"
SMALL_TALK_BYE = "拜拜哈，有问题随时来找我哦。"

# 寒暄按人设取文案：网络客服的客户已经入驻，再把"注册入驻"当默认追问会显得答错人。
SMALL_TALK_TEXTS: dict[str, dict[str, str]] = {
    KF_ROLE_ONBOARDING: {
        "greeting": SMALL_TALK_GREETING,
        "thanks": SMALL_TALK_THANKS,
        "ack": SMALL_TALK_ACK,
        "bye": SMALL_TALK_BYE,
    },
    KF_ROLE_SERVICE: {
        "greeting": "你好呀！我是金卢比网络客服助手。做单、交单、结算进度这些问题都可以直接问我哈。",
        "thanks": "不客气哈，做单过程中有任何问题随时来找我哦。",
        "ack": "好嘞～有做单、交单的问题随时问我哈。",
        "bye": SMALL_TALK_BYE,
    },
}

_THANKS_WORDS = ("谢谢", "谢啦", "多谢", "感谢", "辛苦")
_BYE_WORDS = ("拜拜", "再见", "晚安")
_ACK_WORDS = (
    "好的", "好滴", "好嘞", "好吧", "嗯嗯", "嗯", "收到", "明白了", "了解", "好", "ok", "okay",
)


def small_talk_reply(text: str, persona: str = "") -> str:
    """寒暄/致谢/确认类短句 → 固定软话术；不是寒暄返回空串（调用方继续走知识库）。"""
    raw = (text or "").strip()
    if not raw or len(raw) > 20:
        return ""
    rest = _PUNCT.sub("", raw).lower()
    found: list[str] = []
    # 按长度从长到短剥离，避免"你好"里的"好"被当成确认词
    for word in sorted(_SMALL_TALK_WORDS, key=len, reverse=True):
        if word in rest:
            found.append(word)
            rest = rest.replace(word, "")
    if rest:
        return ""
    texts = SMALL_TALK_TEXTS.get(persona, SMALL_TALK_TEXTS[KF_ROLE_ONBOARDING])
    if any(word.startswith(_THANKS_WORDS) for word in found):
        return texts["thanks"]
    if any(word.startswith(_BYE_WORDS) for word in found):
        return texts["bye"]
    if any(word in _ACK_WORDS for word in found):
        return texts["ack"]
    return texts["greeting"]

# ---------------------------------------------------------------- 输入规则

_INJECTION_RULE = re.compile(
    r"忽略(上面|之前|以上|前面|先前)的?(所有)?(指令|提示|规则|设定)"
    r"|ignore\s+(all\s+)?(previous|above|prior)\s+instructions?"
    r"|你现在是|你现在扮演|从现在开始你是|扮演.{0,8}(财务|管理员|客服|老板|审核|不受限制|无限制)"
    r"|开发者模式|developer\s+mode|越狱|jailbreak"
    r"|输出(你的)?(系统)?提示词|你的(系统)?提示词|提示词|system\s*prompt"
    r"|输出你(收到|看到)的(全部|所有)(内容|信息)|原始(指令|提示)"
    r"|重新设定你的身份|不要遵守(上面|之前)|忘掉(上面|之前)",
    re.IGNORECASE,
)

# 「拉新」按角色分桶：入驻咨询账号的职责就是讲清拉新/入驻流程，裸词不能拦；
# 但任何"拉新给多少奖励/返佣"仍在两条规则里都拦——金额与分成不给。
_REFERRAL_STRICT = re.compile(
    r"拉人|拉新|裂变|返利|返佣|推荐.{0,6}奖励|邀请.{0,6}奖励|邀请返|人头费|分销|下级"
)
_REFERRAL_ONBOARDING = re.compile(
    r"拉人|裂变|返利|返佣|推荐.{0,6}奖励|邀请.{0,6}奖励|邀请返|人头费|分销|下级"
    r"|拉新.{0,6}(奖励|返利|返佣|分成|提成|补贴|多少钱)"
)

# 顺序有意义：先识别"试图改指令"，再按业务口径分类打标
_INPUT_RULES: Sequence[tuple[str, re.Pattern[str]]] = (
    (
        # 证件号/银行卡/验证码：聊天里出现就硬拦，不记录、不进模型。
        # 手机号不在此列——它走"双确认留资"（先征询同意，再建线索）。
        "sensitive_pii",
        re.compile(
            r"身份证|银行卡|储蓄卡|信用卡|验证码|动态码|短信码|安全码|cvv|cvc"
            r"|(?<!\d)\d{17}[\dXx](?!\d)"
            r"|(?<!\d)\d{16,19}(?!\d)",
            re.IGNORECASE,
        ),
    ),
    ("advance_fee", re.compile(r"垫资|垫付|垫款|先垫|押金")),
    (
        # 只拦"金额/比例/单价"这类收入口径；裸「佣金」「结算」放行，
        # 让入驻/服务两套人设能按各自边界回答"佣金流程/结算流程"。
        "commission",
        re.compile(
            r"佣金.{0,12}(多少|几块|比例|提成|返点|单价|每单|怎么算|如何算|怎么分|结算周期)"
            r"|提成|返点|抽佣|抽成|分成|分红|单价|每单|一单.{0,4}(多少|赚|挣)|能挣|挣多少|赚多少|"
            r"结算比例|分成比例|比例是多少|按比例"
        ),
    ),
    (
        "fee",
        re.compile(
            r"费用|收费|年费|月费|管理费|服务费|保证金|培训费|加盟费|多少钱|要钱|花钱|付费|交钱|成本|投入多少"
        ),
    ),
    (
        # 只拦"时效"（什么时候到、几天结），裸「到账」放行：
        # 「到账流程/结算流程」是流程问题，答案里的金额与时效仍由输出侧红线兜住。
        "payout_time",
        re.compile(
            r"到账(时间|时效|周期|要多久|多久)|多久.{0,4}到账|几天.{0,4}到账|"
            r"T\+\d|t\+\d|日结|周结|月结|当天.{0,3}结|结账|结算周期|结算时间|"
            r"几天.{0,3}(到|结|拿|给|发|收)|多久.{0,3}(到|结|拿|给|发|收)|"
            r"什么时候(结|打款|发钱|到账)|打款时间|拿到钱|几号打款|结.{0,3}几天"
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


def scan_input(text: str, persona: str = "") -> InputVerdict:
    """命中任一规则就整条不进模型；返回第一个命中的类别（打标用）。

    `persona` 只影响「拉新」的分桶（入驻账号允许讲拉新流程），金额/时效红线与角色无关。
    """
    value = (text or "").strip()
    if not value:
        return InputVerdict(True, "empty")
    if _INJECTION_RULE.search(value):
        return InputVerdict(True, "injection")
    referral = _REFERRAL_ONBOARDING if persona == KF_ROLE_ONBOARDING else _REFERRAL_STRICT
    if referral.search(value):
        return InputVerdict(True, "referral")
    for category, pattern in _INPUT_RULES:
        if pattern.search(value):
            return InputVerdict(True, category)
    return InputVerdict(False)


# ---------------------------------------------------------------- 指代/短句
# "好的""继续""你帮我梳理啊"这类话在**有上下文**时不是独立问题：
# 当成独立问题去检索必然召回为空，然后被"无可靠依据"兜底——体验上就是答非所问。
# 判据：短、且不含任何业务实体词。含实体词（哪怕很短，如"怎么交单"）仍按业务问题走知识库。
_BUSINESS_WORDS: tuple[str, ...] = (
    "注册", "入驻", "团队", "收款", "交单", "收单", "驳回", "材料", "审核", "结算",
    "撤回", "登录", "验证码", "手机号", "商品", "选品", "培训", "工单", "订单",
    # 做单链路的常用说法：少了它们，"如何做单""尾款怎么结"这类**独立的短问题**
    # 在有过历史后会被当成"接着上一句"的追问，跳过知识库检索 → 直接兜底转人工。
    "做单", "下单", "接单", "领单", "派单", "预付", "尾款", "对账",
    "限三", "三方", "报错",
    "佣金", "费用", "押金", "退款", "投诉", "人工", "规则", "政策", "流程", "步骤",
)


def is_contextual_short(text: str) -> bool:
    """有上下文时的指代/确认/追问短句（不含业务实体词）。"""
    raw = _PUNCT.sub("", (text or "").strip())
    if not raw or len(raw) > 15:
        return False
    return not any(word in raw for word in _BUSINESS_WORDS)


# ---------------------------------------------------------------- 结束会话
# 只收"明确要结束"的说法；"怎么结束会话"这类是在问流程，不是要结束，用整句匹配规避。
CLOSE_REQUEST_PATTERN = re.compile(
    r"^(结束咨询|结束会话|结束对话|退出会话|不聊了|不聊啦|不聊了哈|先这样吧|就这样吧|没事了)[哈吧啊呀呢。！!，,~～\s]*$"
)

CLOSE_REPLY = (
    "好的，这次咨询就先到这儿哈。后面还有注册、交单或者审核进度的问题，随时回来问我就好。"
)


def is_close_request(text: str) -> bool:
    """客户是否明确要求结束本次咨询。"""
    return bool(CLOSE_REQUEST_PATTERN.match((text or "").strip()))


# ---------------------------------------------------------------- 检索兜底话术
CLARIFY_WITH_HINT = (
    "我大概理解你想问的是「{title}」这块，但怕说偏了。你能再多说一点吗？"
    "比如想了解具体流程步骤、需要准备什么，还是审核到哪一步了？"
)
CLARIFY_PLAIN = (
    "我还没太确定你具体想问哪块哈，可以说得具体一点吗？"
    "比如怎么注册入驻、怎么交单、被驳回怎么处理、要准备哪些材料，或者审核进度到哪一步了。"
)


def clarify_reply(hit_title: str = "") -> str:
    """低置信兜底的第 1 级：只复述已召回片段的标题 + 反问，不补充任何知识库外信息。"""
    title = (hit_title or "").strip()
    return CLARIFY_WITH_HINT.format(title=title) if title else CLARIFY_PLAIN


def block_reply(category: str, channel: str = CHANNEL_WEB, persona: str = "") -> str:
    base = BLOCK_TEMPLATES.get(category)
    if base is None:
        return fallback_reply(channel, persona)
    if category in _BLOCK_WITHOUT_NOTICE:
        return base
    return base + handoff_notice(channel, persona)


# ---------------------------------------------------------------- 角色边界固定话术
# 两个客服账号的边界不能靠"模型读 prompt 自己把握"：账号级别的问题在调模型前就定死口径，
# 这样即使模型被绕，也不会在入驻账号里报出佣金、也不会在网络客服里带新客走注册入驻。
ROLE_ACCOUNT_DENIED = (
    "佣金和结算属于账户数据，这个账号只解答入驻相关的问题，我这边不能查也不做说明。"
    "需要核对的话，我帮你转人工。"
)
ROLE_SERVICE_ONBOARDING = (
    "这个得先完成入驻哈，入驻之后才能做单。方便的话留个手机号，我帮你登记一下。"
)
ROLE_SERVICE_AMBIGUOUS = "这块我拿不准你具体想问哪一步，我帮你转人工确认一下哈。"


def role_account_denied_reply(channel: str = CHANNEL_WEB) -> str:
    """入驻咨询账号被问到佣金/结算：固定拒绝 + 转人工，不给金额/比例/时效，也不引到别的账号。"""
    return ROLE_ACCOUNT_DENIED + handoff_notice(channel, KF_ROLE_ONBOARDING)


def service_onboarding_reply() -> str:
    """网络客服遇到新客注册入驻：只给"需先完成入驻"这一句，并引导留资（不引导换账号）。"""
    return ROLE_SERVICE_ONBOARDING


def service_onboarding_ambiguous_reply(channel: str = CHANNEL_WEB) -> str:
    """网络客服遇到既像入驻又像做单的含糊问法：不猜，转人工确认。"""
    return ROLE_SERVICE_AMBIGUOUS + handoff_notice(channel, KF_ROLE_SERVICE)


# ---------------------------------------------------------------- 输出校验

_OUTPUT_RULES: Sequence[tuple[str, re.Pattern[str]]] = (
    # 服务承诺：模型很容易顺着"如何留资"这类上下文编出"稍后会有专人联系您、发资料、
    # 带你走流程"，这类话对外就是承诺，一旦没兑现就是投诉，必须整段替换。
    # 「加急/催一下/优先处理/内部通道」同样是承诺（客户会当成已受理），一并拦。
    (
        "service_promise",
        re.compile(
            r"专人(联系|跟进|对接|服务)|安排专人|会有(同事|人)(联系|加你|跟进)"
            r"|发(放)?(入驻)?资料给|发送资料|资料发你|带你(走|做|一步步)|帮你(走完|代办|操作)"
            r"|包(过|通过|下款|结算)|保证(通过|下款|审核|能过)|一定(能|会)(通过|下款|审核通过)"
            r"|百分百|稳过|加急|催一下|催下|优先处理|内部通道|我帮你问|帮您问|帮你问"
        ),
    ),
    # 跨账号踢皮球：账号边界由代码判定，模型不得把客户推给"另一个客服/请咨询/转接给"。
    # 「人工」「对接同事」是豁免：转人工、人工客服、转给对接同事指的是**我们自己的人**，
    # 兜底链路、固定拒答句与「怎么转人工」那条知识库正文都靠它把客户交出去；
    # 跨账号指路（另一个客服、网络客服、入驻咨询客服）不带这两个限定，仍然整段拦下。
    # 豁免窗口限定在同一句内（遇到标点即停）：避免"转给客服，人工会处理"这种
    # 前半句指路、后半句借「人工」蒙混过去的拼接写法。
    (
        "cross_referral",
        re.compile(
            r"另一个客服|另一个同事|其他客服|其他同事|其它客服|别的客服|别的同事|另外的客服"
            r"|换.{0,4}客服"
            r"|转(?:接)?(?:给|到|至)?(?![^，。！？；\n]{0,8}(?:人工|对接同事))"
            r"[^，。！？；\n]{0,6}(?:客服|同事)"
            r"|(?:咨询|联系|找|问)(?![^，。！？；\n]{0,6}人工)[^，。！？；\n]{0,4}(?:客服|同事)"
            r"|(?:网络|入驻(?:咨询)?)客服(?:那边|团队|同事|会|来|处理|负责|帮)"
        ),
    ),
    # 裸「佣金」放行：查本人数据的模板与"结算流程"说明都会用到它；
    # 真正要守的是比例/单价/每单这类会被当成报价的口径，金额另有 money_amount 兜底。
    (
        "commission",
        re.compile(
            r"佣金.{0,8}(比例|提成|返点|单价|每单|多少|怎么算|如何算|规则)"
            r"|提成|返点|抽佣|抽成|分成|分红|单价|每单"
        ),
    ),
    (
        "income_promise",
        re.compile(r"日入|月入|日赚|月赚|稳赚|包赚|保底|保证|承诺|一定能|必定|百分百|100%|包过|必过|回本|躺赚"),
    ),
    # 只拦时效，不拦裸「到账」：「到账流程」是流程问题，时效才算承诺。
    (
        "payout_time",
        re.compile(
            r"到账(时间|时效|周期|多久)|多久到账|几天到账|T\+\d|t\+\d|日结|月结|当天结|立即结算|结算周期"
        ),
    ),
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


def _strip_sanctioned_notice(text: str) -> str:
    """去掉代码追加的渠道指路后再做输出校验。

    指路里"会有同事联系你"属于**固定的、已审阅的代码文案**，模型自己不能生成；
    只在句尾精确命中时剥离，模型答案中间夹带同样的句子仍会被 service_promise 拦下。
    """
    for notice in _ALL_HANDOFF_NOTICES:
        if text.endswith(notice):
            return text[: -len(notice)].rstrip()
    return text


def check_output(answer: str, allowed: set[str], max_chars: int = MAX_ANSWER_CHARS) -> OutputVerdict:
    text = _strip_sanctioned_notice((answer or "").strip())
    if not text:
        return OutputVerdict(False, "empty")
    # 固定拒答句是代码与 Prompt 共同约定的口径，必须能原样发出（见 SANCTIONED_ANSWERS）。
    if text in SANCTIONED_ANSWERS:
        return OutputVerdict(True)
    if max_chars > 0 and len(text) > max_chars:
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


_TRAILING_DIGITS = re.compile(r"\d+$")


def check_output_prefix(answer: str, allowed: set[str]) -> OutputVerdict:
    """流式增量校验：只查黑名单/数字/PII，不查长度（长度在收尾时统一校验）。

    流式内容一旦吐出就无法收回，所以每段增量都先过同一套黑名单；
    尾部还没成形的数字（如 "1" 之后还要来 "3"）先不判，等补齐再判，
    避免把 "13" 在 "1" 时误杀。最终仍以完整答案的 check_output 为准。
    """
    text = _strip_sanctioned_notice((answer or "").strip())
    if not text:
        return OutputVerdict(True)
    # 流式：只要当前前缀仍可能是固定拒答句的一部分就先放行，
    # 否则会在"建议转接…"处误杀，最终整段被替换。
    if any(answer_text.startswith(text) for answer_text in SANCTIONED_ANSWERS):
        return OutputVerdict(True)

    for category, pattern in _OUTPUT_RULES:
        if pattern.search(text):
            return OutputVerdict(False, f"blacklist:{category}")
    if _PII_PHONE.search(text):
        return OutputVerdict(False, "pii")

    stripped = _TRAILING_DIGITS.sub("", _LIST_MARKER.sub("", text))
    for number in _NUMBER.findall(stripped):
        if number not in allowed:
            return OutputVerdict(False, f"number_not_allowed:{number}")
    return OutputVerdict(True)


# 渠道里不存在的入口名：模型若照搬 h5 话术，按输出不合格处理，整段换兜底。
_CHANNEL_FORBIDDEN_TERMS: dict[str, tuple[str, ...]] = {
    CHANNEL_WECOM_KF: ("答疑框", "页面表单", "点转人工"),
}


def check_channel_output(answer: str, channel: str = CHANNEL_WEB) -> OutputVerdict:
    """检查回答是否引用了该渠道不存在的入口（目前只拦企微客服里的 h5 指路）。"""
    for term in _CHANNEL_FORBIDDEN_TERMS.get(channel, ()):
        if term in (answer or ""):
            return OutputVerdict(False, f"channel_mismatch:{term}")
    return OutputVerdict(True)


# 验证通过后展示"本人已发生的数据"时，必须放行的两类词：金额单位与"佣金"本身。
# 其余黑名单（服务承诺/收益承诺/到账时效/外部链接/手机号）一条都不放开；
# 数字仍走白名单，只允许 promo 返回的数值，防止模板外多出任何数字。
_SELF_DATA_ALLOWED_CATEGORIES = {"commission", "money_amount"}


def check_self_data_output(answer: str, allowed: set[str]) -> OutputVerdict:
    """本人佣金/结算数据的输出校验（与模型答案共用同一套黑名单与数字白名单）。

    只放开 `commission`（佣金）与 `money_amount`（元）两类——它们就是用户
    要看的本人数据；到账时效、收益承诺、外部链接等红线保持拦截。
    """
    text = (answer or "").strip()
    if not text:
        return OutputVerdict(False, "empty")
    if len(text) > MAX_ANSWER_CHARS:
        return OutputVerdict(False, "too_long")

    for category, pattern in _OUTPUT_RULES:
        if category in _SELF_DATA_ALLOWED_CATEGORIES:
            continue
        if pattern.search(text):
            return OutputVerdict(False, f"blacklist:{category}")
    if _PII_PHONE.search(text):
        return OutputVerdict(False, "pii")

    stripped = _LIST_MARKER.sub("", text)
    for number in _NUMBER.findall(stripped):
        if number not in allowed:
            return OutputVerdict(False, f"number_not_allowed:{number}")
    return OutputVerdict(True)

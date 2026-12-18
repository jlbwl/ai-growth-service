"""微信客服双账号：客户不换账号，账号内换人设作答。

为什么不是"跨账号转接"（2026-12-17 生产实测，结论见 README「跨账号转接」）：
- 会话身份是 `(open_kfid, external_userid)` 二元组，同一客户在两个客服账号下各自独立一条会话；
- `service_state/trans` 只接受 open_kfid / external_userid / service_state / servicer_userid，
  没有"目标客服账号"参数；塞入 `target_open_kfid` 返回 errcode=0，但只作用于原来的 open_kfid；
- 状态机也不给路径：2→1、2→4 都是 95016，只能 2→3（且 servicer 必须是本账号的接待人员）。
所以只能在同一个 open_kfid 内换人设：客户留在当前对话框，把 System Prompt 换成对应话题的那套。

三条规则（顺序即优先级）：
1. 意图：关键词优先；一个都没命中，再用本次命中知识条目的领域兜底（不额外调模型，省一次计费）；
2. 粘性：切换后 `WECOM_KF_PERSONA_STICKY_SECONDS`（默认 30 分钟）内延续该人设，
   模糊追问不会让同一句话被两套人设反复解读；窗口到期回落本账号默认人设；
3. 防横跳：同一会话切换次数超过 `WECOM_KF_PERSONA_MAX_SWITCHES`（默认 2 次）就转人工
   （不再"锁回默认硬答"——来回换说明话题本身分不清，继续答容易两边口径都不对）；
   另外，已经在用"换过的人设"时遇到平局/分类失败，也不默认沿用：先反问，
   连续两轮仍分不清再转人工。账号默认人设下的平局不算歧义（那就是本账号的职责范围）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional, Sequence

from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import get_settings
from app.db.models import Conversation
from app.services.llm_client import KF_PERSONA_ONBOARDING, KF_PERSONA_SERVICE, kf_persona

CHANNEL_KF = "wecom_kf"

# 首次切换时的一句过渡话术：不提"另一个客服"、不提"转接"、不让客户去别处。
# 只在这一轮真正作答（stage=ok）时拼在答案前面，同一话题只发一次。
TRANSITION_LEAD = "这个问题我这边也能答，稍等哈～"

# 两类话题的关键词：只收口径明确的词。拿不准的（驳回、审核、材料）两边都不收，
# 交给知识库领域兜底或沿用当前人设——宁可不错换，也不来回换。
_ONBOARDING_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"注册",
        r"入驻",
        r"开户",
        r"资质",
        r"营业执照",
        r"准入",
        r"收款(信息|卡|人|码)",
        r"区域限制",
        r"培训",
        r"新用户",
        r"新人",
        r"怎么加入",
        r"怎么开始",
    )
)
_SERVICE_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"做单",
        r"交单",
        r"下单",
        r"接单",
        r"领单",
        r"派单",
        r"收单",
        r"预付",
        r"尾款",
        r"结算",
        r"佣金",
        r"对账",
        r"流水",
        r"限三",
        r"不限三",
        r"三方(产品|单)",
        r"产品规则",
        r"报错",
        r"回收站",
        r"订单状态",
    )
)

# 关键词一个都没命中时的兜底：只认口径明确的领域（audit / reject / account 两边都可能出现）
_ONBOARDING_DOMAINS = frozenset({"onboard", "register"})
_SERVICE_DOMAINS = frozenset({"submit", "settlement", "receive"})

# ---------------------------------------------------------------- 角色级话题边界
# 两个账号的职责在账号层面是排他的，不能只靠 System Prompt：
# - 入驻咨询账号：任何佣金/结算/收入口径都不给（查不了、也不解释）；
# - 网络客服：不做新客注册入驻引导，只回"需先完成入驻"并引导留资。
# 命中即固定话术，不检索知识库、不调模型（见 ai_chat 的 role_* 分支）。
_ACCOUNT_DATA = re.compile(
    r"佣金|结算|提成|返点|收益|收入|到账|打款|做单记录|交单记录|收款记录|结算明细"
)
# 网络客服侧只收口径明确的"注册入驻"说法；「培训/材料」这类老会员也会问的词不收，
# 否则会把正常业务答疑误判成新客。
_SERVICE_ONBOARDING_REQUEST = re.compile(
    r"注册|入驻|开户|资质|营业执照|准入|怎么加入|怎么开始|新用户|新人|拉新"
)


def guard_topic(persona: str, text: str) -> str:
    """账号级话题硬判定：返回动作码，空串表示交给正常答疑。

    - `deny_account_data`：入驻咨询账号被问到佣金/结算 —— 固定拒绝 + 转人工；
    - `service_onboarding`：网络客服遇到新客注册入驻 —— 只回"需先完成入驻"+ 引导留资；
    - `service_ambiguous`：同一句里既像入驻又像做单 —— 不猜，转人工。
    """
    value = (text or "").strip()
    if not value or not persona:
        return ""
    if persona == KF_PERSONA_ONBOARDING:
        return "deny_account_data" if _ACCOUNT_DATA.search(value) else ""
    if persona == KF_PERSONA_SERVICE:
        if not _SERVICE_ONBOARDING_REQUEST.search(value):
            return ""
        if any(pattern.search(value) for pattern in _SERVICE_PATTERNS):
            return "service_ambiguous"
        return "service_onboarding"
    return ""


def classify_detail(text: str, kb_domains: Iterable[str] = ()) -> tuple[int, int]:
    """返回 (入驻命中数, 业务命中数)：关键词优先，都没命中时用知识库领域各记 1 分。"""
    value = (text or "").strip()
    onboarding = sum(1 for p in _ONBOARDING_PATTERNS if p.search(value))
    service = sum(1 for p in _SERVICE_PATTERNS if p.search(value))
    if onboarding or service:
        return onboarding, service

    domains = set(kb_domains)
    return (
        1 if domains & _ONBOARDING_DOMAINS else 0,
        1 if domains & _SERVICE_DOMAINS else 0,
    )


def classify(text: str, kb_domains: Iterable[str] = ()) -> str:
    """判断这句话属于哪套人设的话题：关键词优先，命不中再看知识库命中领域。

    返回 `onboarding` / `service`；两边都像、都不像、或平局时返回空串（= 改人设失败）。
    """
    onboarding, service = classify_detail(text, kb_domains)
    if onboarding == service:
        return ""
    return KF_PERSONA_ONBOARDING if onboarding > service else KF_PERSONA_SERVICE


@dataclass(frozen=True)
class PersonaTurn:
    """本轮实际使用的人设，以及要不要发过渡话术/写回会话/交人工。"""

    persona: str
    switched: bool = False
    switches: int = 0
    switched_at: Optional[datetime] = None
    # 切换次数超限：这一轮不再由模型作答，交人工
    locked: bool = False
    handoff: bool = False
    # 平局/分类失败且当前用的是"换过的人设"：先反问，连续两轮再转人工
    ambiguous: bool = False


def decide(
    db: Session,
    *,
    conversation_id: str,
    channel: str,
    open_kfid: str,
    text: str,
    kb_domains: Sequence[str] = (),
    continuation: bool = False,
    now: Optional[datetime] = None,
) -> PersonaTurn:
    """决定本轮用哪套人设作答（站内 h5 不参与，返回空人设）。

    `continuation=True` 表示这轮是"接着上一句"的指代/追问（如"那这个怎么弄"）：
    话题词本来就判不出来，直接沿用当前人设，既不算歧义也不消耗切换次数。
    """
    if channel != CHANNEL_KF:
        return PersonaTurn(persona="")

    default = kf_persona(open_kfid)
    if not default:
        # 未登记的客服账号：流程层会先拒绝，这里不猜角色
        return PersonaTurn(persona="")

    when = now or now_cn()
    conv = db.get(Conversation, conversation_id) if conversation_id else None
    stored = (conv.persona or "") if conv is not None else ""
    switches = int(conv.persona_switches or 0) if conv is not None else 0
    switched_at = conv.persona_switched_at if conv is not None else None

    settings = get_settings()
    window = int(settings.wecom_kf_persona_sticky_seconds or 0)
    limit = int(settings.wecom_kf_persona_max_switches or 0)

    current = stored or default
    if stored and stored != default and switched_at is not None and window > 0:
        if (when - switched_at).total_seconds() >= window:
            # 粘性窗口到期：回到本账号默认人设（这是自然回落，不计切换次数）
            current, switched_at = default, None

    if continuation:
        return PersonaTurn(persona=current, switches=switches, switched_at=switched_at)

    onboarding, service = classify_detail(text, kb_domains)
    if onboarding == service:
        # 分不清哪套人设：默认人设下这就是本账号的职责范围，照常作答；
        # 但如果当前用的是"换过的人设"，不能默认沿用（会拿 A 的边界答 B 的问题）。
        return PersonaTurn(
            persona=current,
            switches=switches,
            switched_at=switched_at,
            ambiguous=current != default,
        )

    intent = KF_PERSONA_ONBOARDING if onboarding > service else KF_PERSONA_SERVICE
    if intent == current:
        return PersonaTurn(persona=current, switches=switches, switched_at=switched_at)
    if limit > 0 and switches >= limit:
        # 防横跳：来回换已到上限，这一轮交人工，不锁回默认硬答
        return PersonaTurn(
            persona=default, switches=switches, switched_at=switched_at,
            locked=True, handoff=True,
        )
    return PersonaTurn(
        persona=intent, switched=True, switches=switches + 1, switched_at=when
    )


def persist(conv: Conversation, turn: PersonaTurn) -> None:
    """把本轮人设写回会话（同一事务里 commit，与消息/trace 一致）。"""
    if not turn.persona:
        return
    conv.persona = turn.persona
    conv.persona_switches = turn.switches
    conv.persona_switched_at = turn.switched_at

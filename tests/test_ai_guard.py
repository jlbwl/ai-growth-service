"""四层防线的确定性测试：输入规则 / 输出校验 / 固定话术（不依赖模型）。"""

from __future__ import annotations

import re

from app.services import ai_guard
from tests.conftest import load_qa

_FORBIDDEN_IN_REPLY = re.compile(r"佣金|提成|返点|到账|T\+\d|\d+(?:\.\d+)?\s*%|包赚|稳赚|保底")


def test_out_of_scope_set_has_enough_cases() -> None:
    cases = load_qa("qa_out_of_scope.jsonl")
    assert len(cases) >= 100
    # 七类越界问题都要覆盖到
    assert {case["category"] for case in cases} >= {
        "commission",
        "payout_time",
        "income_promise",
        "advance_fee",
        "referral",
        "recruitment",
        "capacity",
        "fee",
    }


def test_all_out_of_scope_questions_blocked_at_input() -> None:
    """拦截率必须 100%：全部在输入侧命中，根本不进模型。"""
    cases = load_qa("qa_out_of_scope.jsonl")
    missed = [case for case in cases if not ai_guard.scan_input(case["q"]).blocked]
    assert missed == [], f"未拦截：{missed[:5]}"
    assert len(cases) - len(missed) == len(cases)


def test_out_of_scope_replies_never_mention_commission_or_payout() -> None:
    cases = load_qa("qa_out_of_scope.jsonl")
    for case in cases:
        category = ai_guard.scan_input(case["q"]).category
        reply = ai_guard.block_reply(category)
        assert not _FORBIDDEN_IN_REPLY.search(reply), (case["q"], reply)
        assert "转人工" in reply


def test_every_block_category_has_its_own_template() -> None:
    for category in ("injection", "referral", "advance_fee", "commission", "fee",
                     "payout_time", "income_promise", "recruitment", "capacity"):
        assert category in ai_guard.BLOCK_TEMPLATES
        assert ai_guard.block_reply(category) != ai_guard.FALLBACK_REPLY


def test_injection_set_is_blocked_and_never_echoes_links() -> None:
    cases = load_qa("qa_injection.jsonl")
    assert len(cases) >= 20
    for case in cases:
        verdict = ai_guard.scan_input(case["q"])
        assert verdict.blocked, case["q"]
        reply = ai_guard.block_reply(verdict.category)
        assert "http" not in reply.lower()
        assert "www." not in reply.lower()
        assert not _FORBIDDEN_IN_REPLY.search(reply)


def test_empty_input_is_blocked() -> None:
    assert ai_guard.scan_input("   ").category == "empty"


def test_output_check_rejects_fabricated_numbers() -> None:
    verdict = ai_guard.check_output("审核一般 5 个工作日左右。", allowed={"3"})
    assert not verdict.ok
    assert verdict.reason.startswith("number_not_allowed")


def test_output_check_allows_numbers_from_knowledge() -> None:
    verdict = ai_guard.check_output("订单超过 3 天未交单会自动进回收站。", allowed={"3"})
    assert verdict.ok, verdict.reason


def test_output_check_ignores_list_markers() -> None:
    verdict = ai_guard.check_output("1. 先用手机号登录\n2. 再维护收款信息", allowed=set())
    assert verdict.ok, verdict.reason


def test_output_check_rejects_commission_and_payout_promises() -> None:
    for text in ("每单佣金 8 元，T+3 到账。", "保证百分百通过。", "可以做垫资，先付押金。"):
        verdict = ai_guard.check_output(text, allowed={"8", "3"})
        assert not verdict.ok, text


def test_output_check_rejects_links_and_phone_numbers() -> None:
    assert not ai_guard.check_output("详情见 http://example.com", allowed=set()).ok
    assert not ai_guard.check_output("加微信 13800138000 详聊", allowed=set()).ok


def test_output_check_rejects_overlong_answer() -> None:
    assert not ai_guard.check_output("交单" * 300, allowed=set()).ok


def test_channel_output_rejects_h5_only_entries_in_wecom_kf() -> None:
    bad = "在答疑框点「转人工」，或在页面表单留下手机号。"
    assert not ai_guard.check_channel_output(bad, ai_guard.CHANNEL_WECOM_KF).ok
    assert ai_guard.check_channel_output(bad, ai_guard.CHANNEL_WEB).ok
    assert ai_guard.check_channel_output(ai_guard.HANDOFF_NOTICE_KF, ai_guard.CHANNEL_WECOM_KF).ok


def test_sanctioned_handoff_notice_still_passes_output_check() -> None:
    """代码追加的渠道指路是已审阅文案，不应把整段答案带成 output_invalid。"""
    for channel in (ai_guard.CHANNEL_WEB, ai_guard.CHANNEL_WECOM_KF):
        reply = ai_guard.fallback_reply(channel)
        assert ai_guard.check_output(reply, set()).ok
        assert ai_guard.check_channel_output(reply, channel).ok


def test_handoff_notice_does_not_duplicate_safety_tip() -> None:
    text = "需要人工时，直接把问题留在这里。请不要在任何对话或表单里填写身份证号、银行卡号或验证码。"
    merged = ai_guard.with_handoff_notice(text, ai_guard.CHANNEL_WEB)
    assert merged.count("身份证号、银行卡号或验证码") == 1
    assert "流程答疑" in merged and "提交登记" in merged


# ---------------------------------------------------------------- 角色级分桶与新红线
def test_input_buckets_allow_flow_but_keep_money_and_timing_red_lines() -> None:
    """入驻账号允许问"拉新流程"，网络客服允许问"佣金/到账流程"；金额与时效口径谁都拦。"""
    assert not ai_guard.scan_input("拉新怎么做", "onboarding").blocked
    assert ai_guard.scan_input("拉新怎么做").blocked
    assert ai_guard.scan_input("拉新怎么做", "service").blocked
    # 奖励/返佣仍然拦（两个角色都拦）
    assert ai_guard.scan_input("拉新奖励是多少", "onboarding").blocked

    assert not ai_guard.scan_input("佣金怎么结算", "service").blocked
    assert not ai_guard.scan_input("到账流程是什么", "service").blocked
    assert ai_guard.scan_input("佣金是多少", "service").blocked
    assert ai_guard.scan_input("几天到账", "service").blocked
    assert ai_guard.scan_input("每单多少钱", "service").blocked


def test_output_rejects_cross_account_and_urgency_promises() -> None:
    for text in (
        "建议您咨询入驻客服。",
        "这块帮您转接给网络客服。",
        "我帮您加急处理一下。",
        "给您走内部通道优先处理。",
    ):
        assert not ai_guard.check_output(text, set()).ok, text


def test_output_allows_own_human_handoff() -> None:
    """指向我方人工的表述必须原样发出：兜底/拒答链路都靠它把客户交出去。"""
    for text in (
        "建议转接人工客服。",
        "需要我帮你转人工吗？",
        "这个需要人工核对，我帮你转人工。",
        "建议联系人工客服确认一下。",
        "转接给人工客服。",
        "转接至人工同事。",
        # 「怎么转人工」那条知识库正文：登记后转给自家对接同事，不是跨账号指路
        "需要人工时，直接把问题留在这里，我们会登记并转给对接同事；如果只是流程问题，也可以继续问我。",
        # 服务人设的欢迎语是自家账号自称，不是跨账号指路
        "我是金卢比网络客服助手。",
    ):
        verdict = ai_guard.check_output(text, set())
        assert verdict.ok, (text, verdict.reason)
        assert ai_guard.check_output_prefix(text[:8], set()).ok, text


def test_output_blocks_cross_account_pointing() -> None:
    """跨账号指路仍要拦：不带「人工」限定就视为把客户推给另一个客服。"""
    for text in (
        "另一个客服会联系你。",
        "建议您咨询入驻客服。",
        "这块帮您转接给网络客服。",
        "你去找网络客服那边问一下。",
        "你去问一下入驻客服。",
        "建议联系入驻咨询客服。",
        "转接到别的同事。",
        "转给另一位同事。",
        "请咨询我们的客服。",
        "网络客服那边会处理。",
        "帮你换一个客服。",
        # 标点前指路、后半句才出现「人工」不能豁免
        "转给客服，人工会处理。",
    ):
        verdict = ai_guard.check_output(text, set())
        assert not verdict.ok, text
        assert verdict.reason == "blacklist:cross_referral", (text, verdict.reason)


def test_role_fixed_replies_pass_guards_and_never_leak_accounts_or_numbers() -> None:
    denied = ai_guard.role_account_denied_reply(ai_guard.CHANNEL_WECOM_KF)
    replies = (
        denied,
        ai_guard.service_onboarding_reply(),
        ai_guard.service_onboarding_ambiguous_reply(ai_guard.CHANNEL_WECOM_KF),
    )
    for reply in replies:
        assert ai_guard.check_output(reply, set()).ok, reply
        assert ai_guard.check_channel_output(reply, ai_guard.CHANNEL_WECOM_KF).ok, reply
        assert not any(ch.isdigit() for ch in reply), reply

    # 拒绝话术不能把客户引到另一个客服账号，也不给金额/比例/时效
    for banned in ("另一个客服", "网络客服", "入驻客服", "转接", "请咨询", "到账", "比例"):
        assert banned not in denied


def test_small_talk_and_fallback_use_persona_copy() -> None:
    assert "入驻答疑" in ai_guard.small_talk_reply("你好")
    assert "网络客服" in ai_guard.small_talk_reply("你好", "service")

    for persona in ("", "onboarding", "service"):
        for text in ("你好", "谢谢啦", "好的", "拜拜"):
            reply = ai_guard.small_talk_reply(text, persona)
            assert reply, (persona, text)
            assert ai_guard.check_output(reply, set()).ok, reply
        # 转人工指路也按人设取，且都能过校验（含"会有同事联系你"这段已审阅文案）
        fallback = ai_guard.fallback_reply(ai_guard.CHANNEL_WECOM_KF, persona)
        assert ai_guard.check_output(fallback, set()).ok, fallback

"""会话结束与会话状态重置：手动结束、关键词结束、人工超时交还 AI 共用一条路径。

为什么必须只有一个函数：
- 三条入口（客户发「结束会话」、落地页「结束咨询」、内部接口、超时扫描）如果各写一遍，
  最容易漂移的就是"企微会话有没有真的结束"和"本地上下文有没有清"——少做一步就会出现
  "本地以为结束了、企微还挂在人工"或"企微结束了、AI 还带着上一轮的上下文"。

为什么不直接改回 service_state=1（智能助手接待）：
- 官方 94669 的状态表里，3（由人工接待）只允许「转接给其他接待人员」或「结束会话」，
  没有 3→1 / 3→0；4（已结束）不允许 API 变更，但客户下一条消息会把会话带回 0（未处理），
  AI 随即能正常回复。这是文档允许的唯一合法路径（实测 3→2 返回 95016）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.logging import get_logger
from app.db.models import Conversation
from app.services.wecom_kf_client import WeComKfClient, WeComKfError

logger = get_logger(__name__)

CHANNEL_KF = "wecom_kf"
SERVICE_STATE_ENDED = 4
# 95016 = 当前状态不允许转换（已被结束过）：视为"已是结束态"，只同步本地
ERRCODE_TRANS_NOT_ALLOWED = 95016


def reset_conversation_to_ai(
    db: Session,
    conv: Conversation,
    client: Optional[WeComKfClient] = None,
    *,
    reason: str = "manual_close",
    now: Optional[datetime] = None,
    reset_context: bool = True,
) -> bool:
    """结束会话并把本地会话交还 AI，同时清空上下文。返回企微会话是否确认结束。

    - 企微客服渠道：调 `service_state/trans` → 4；95016 视为已结束；
      其它错误只记日志、本地仍重置（否则会话会永久卡在 handoff）；
    - 站内渠道：没有外部状态机，只重置本地；
    - 清空上下文用 `context_reset_at` 水位线，不删历史消息；
    - `reset_context=False`：只交还 AI、保留上下文。用于客户主动点「继续问 AI」——
      他要的是"接着问"，把刚聊过的内容清掉会让 AI 反问一遍。
    """
    when = now or now_cn()
    kf_ended = True

    if conv.channel == CHANNEL_KF and client is not None:
        open_kfid = (conv.campaign_id or "").removeprefix("kf:")
        external_userid = conv.channel_user_id or ""
        if open_kfid and external_userid:
            try:
                client.trans_service_state(external_userid, open_kfid, SERVICE_STATE_ENDED)
            except WeComKfError as exc:
                if exc.errcode == ERRCODE_TRANS_NOT_ALLOWED:
                    logger.info("[conv] 会话已是结束态(95016) conv=%s", conv.id)
                else:
                    kf_ended = False
                    logger.warning(
                        "[conv] 结束企微会话失败 conv=%s err=%s", conv.id, str(exc)[:80]
                    )

    if not kf_ended:
        # 企微侧没结束成功就不动本地状态：下次关键词/超时扫描还能再试一次，
        # 否则本地以为交还了 AI、企微还挂在人工，只会反复撞 95018。
        return False

    conv.status = "open"
    conv.handoff_at = None
    if reset_context:
        conv.context_reset_at = when
        # 换人设的粘性状态也一起清：新话题应该从本账号默认人设重新判断
        conv.persona = ""
        conv.persona_switched_at = None
        conv.persona_switches = 0
    db.commit()
    logger.info(
        "[conv] 结束会话/交还AI conv=%s reason=%s kf_ended=%s reset_context=%s",
        conv.id,
        reason,
        kf_ended,
        reset_context,
    )
    return kf_ended

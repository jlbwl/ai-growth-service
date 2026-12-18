"""微信客服（kf）入站编排：验签 → 解密 → 拉取落库 → AI 回复 / 转人工。

为什么是"回调 + 拉取"两段式：企微回调只告诉你"这个客服账号有新消息"，
正文必须拿回调里的 Token 去 `sync_msg` 拉；消息有服务端保留期，
所以顺序固定为**先落库（wecom_kf_inbound）再处理**，处理失败也能重放。

处理策略（与站内答疑共用同一套四层防线与限流，不另起一套判定）：
- 只有 `origin=3`（客户发送）且 `msgtype=text` 的才进 AI；图片/语音等直接转人工；
- AI 回复直接复用 `ai_chat.answer_question`，因此输入拦截、知识库检索、
  System Prompt、输出校验、限流、trace、`human_tasks` 全部一致；
- `handoff=True` 时除了落 `human_tasks`，还要把会话转入"待接入池"（或指定接待人），
  否则企微工作台里这条会话不会出现在人工待接列表——转人工就等于沉底；
- 会话一旦转人工（`conversations.status=handoff`），后续客户消息只记账不再由 AI 插话，
  等人工处理，避免"AI 和客服同时回"。
- 每条客户消息处理前先查企微 `service_state`（官方 94669：0 未处理 / 1 由智能助手接待 /
  2 待接入池排队 / 3 由人工接待 / 4 已结束）：只有 0、1 允许 `send_msg`；2、3 时只记账，
  2 额外落 `human_tasks` 交人工接入，避免盲目发送导致一堆 95018。

欢迎语（`enter_session` 事件）：
- 文案集中在 `ai_chat.KF_WELCOME_TEXTS`，按 `open_kfid` 对应的角色取，流程代码不写文案；
- 角色只认 `WECOM_KF_ROLE_MAP` 的显式映射：未登记账号在 `_handle_row` 就标 failed
  `unknown_kfid`，不回复、也不回落成入驻咨询；
- 事件报文的 `open_kfid/external_userid` 只在 `event` 子对象里（顶层没有），由落库时补齐；
- 只有 `service_state` 为 0/1 才发，2/3/4 或查询失败直接跳过，不重试、不猜状态；
- 发送前过 `ai_guard.check_output`（数字白名单/无承诺/无链接）+ 渠道校验，不过就标 failed；
- 同一会话在 `WECOM_KF_WELCOME_DEDUPE_SECONDS` 内只发一次，客户反复进出不刷屏。

转人工的出口（转人工倒计时 + 可取消）：
- 转人工的那一刻只发一条文本 + 一条只有一个选项的菜单（msgtype=msgmenu，「取消转人工」），
  **先不 trans**：会话留在 state=0/1，本地标记 `handoff_pending`，宽限
  `WECOM_KF_HANDOFF_GRACE_SECONDS`（默认 60s）后才进人工队列；
- 「转人工」类命中时，文本就是倒计时提示本身（不再先发 `ai_guard` 的固定应答，
  同一件事只说一遍）；其它转人工原因（兜底、拦截、非文本消息）仍有各自那条回复；
- 微信消息是静态的：提示里的秒数按配置值写死（配 60 就写 60 秒），**不做跳秒倒计时**；
- 为什么不能转完再发：实测 state=2/3/4 下 send_msg 一律 95018，trans(4) 后立刻发又报 95013。
  留在 state=1 才能保证客户取消时立刻收到一句确认；
- 客户点菜单后，企微按文本消息回传：`msgtype=text` + `text.menu_id`（2026-12-17 生产实测），
  因此不需要额外订阅事件，老的 `text.content` 路径也不受影响；
- 宽限期内点「取消转人工」= 取消待入队，**保留上下文**，当场回一句确认并交还 AI；
- 宽限期内客户直接问别的 = 视为取消转接，清掉待转接标记，由 AI 正常作答；
- 宽限期内客户明确要人工（「转人工」「等人工」等）= 立刻 trans，本地标记 `handoff_wait`，
  改用长阈值，不再抢回会话；
- 宽限到期仍未取消：按原逻辑转人工（有接待人 trans(3)，无接待人/失败回落 trans(2)）。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.config import Settings, get_settings
from app.core.errors import InvalidPayload, RateLimited
from app.core.logging import get_logger
from app.core.wecom_crypto import WeComCrypto, WeComCryptoError
from app.db.models import Conversation, HumanTask, Message
from app.db.wecom_models import WeComKfCursor, WeComKfInbound
from app.services import ai_guard
from app.services.ai_chat import (
    answer_question,
    ip_hash,
    kf_welcome,
    new_id,
    redact_user_text,
)
from app.services.conversation_state import (
    SERVICE_STATE_ENDED,
    reset_conversation_to_ai,
)
from app.services.llm_client import (
    ChatModel,
    get_chat_model,
    kf_persona,
)
from app.services.wecom_kf_client import WeComKfClient, WeComKfError

logger = get_logger(__name__)

CHANNEL = "wecom_kf"
CALLBACK_EVENT = "kf_msg_or_event"
MAX_CALLBACK_BYTES = 64 * 1024
MAX_SYNC_PAGES = 5
ORIGIN_CUSTOMER = 3
ORIGIN_SERVICER = 5  # 接待人员在工作台回复客户

NON_TEXT_REPLY = "目前只支持文字提问，这条内容我已转给人工客服处理。"
RATE_LIMIT_REPLY = "提问有点频繁，请稍后再发一次。"

# 转人工时附带的单选项菜单：客户点它，企微都以 `msgtype=text` + `text.menu_id` 回传
MENU_CANCEL_HANDOFF = "cancel_handoff"
MENU_HEAD = "不想等人工？点下面继续问我"
MENU_ITEMS = ((MENU_CANCEL_HANDOFF, "取消转人工"),)

# 转人工提示：微信消息是静态的，只按配置值写死秒数，不做"跳秒倒计时"。
# 「转人工」类命中时它就是客户收到的唯一一条话术（不再先发 ai_guard 的固定应答），
# 安全提醒并在一条里说完，避免同一件事发两遍。
HANDOFF_PROMPT = (
    "正在为你转接人工同事，{grace} 秒内可以随时取消，继续问我也可以。"
    "为安全起见，请勿发送身份证号、银行卡号或验证码。"
)
# 取消转接后的确认：固定文案，必须能过输出校验（无数字/链接/服务承诺）
CANCEL_HANDOFF_REPLY = "好嘞，那就继续由我帮你答～"

# 宽限期内客户明确要人工：立即 trans，不用等宽限到期
_HUMAN_REQUEST_PATTERN = re.compile(
    r"转人工|人工客服|人工服务|真人|找人工|要人工|等人工|人工接待|叫人工|接人工"
)

# 客户主动要人工：仍算人工接管，但改用长阈值，不按"无人应答"抢回
HANDOFF_WAIT = "handoff_wait"
# 已请求人工但还没 trans：会话仍在 state=0/1，宽限期内等客户取消或到期自动入队
HANDOFF_PENDING = "handoff_pending"


def is_human_request(text: str) -> bool:
    """客户这句话是不是"我要人工"（宽限期内命中就立即转，不等到期）。"""
    return bool(_HUMAN_REQUEST_PATTERN.search(text or ""))

# 企微会话接待状态（service_state/get 返回值，官方《分配客服会话》94669）
SERVICE_STATE_UNTREATED = 0  # 未处理：新会话，允许 send_msg
SERVICE_STATE_ASSISTANT = 1  # 由智能助手接待：允许 send_msg
SERVICE_STATE_QUEUED = 2  # 待接入池排队中：不允许 send_msg，只能转指定接待人员
SERVICE_STATE_HUMAN = 3  # 由人工接待：不允许 send_msg（可转接/结束会话）
SERVICE_STATE_UNKNOWN = -1  # 查询失败：不因此拦消息，靠 95018 兜底

# send_msg 在 state=2/3 时返回的 errcode（官方错误码表未收录，实测返回）
ERRCODE_SESSION_STATUS_INVALID = 95018

# _safe_send 的三种结果
SEND_OK = "ok"
SEND_SESSION_INVALID = "session_invalid"
SEND_FAILED = "failed"

_process_lock = threading.Lock()


# ---------------------------------------------------------------- 解密 / 解析
def _parse_xml(text: str) -> Dict[str, str]:
    """企微回调是最简单的扁平 XML；不引入 defusedxml，但先挡实体注入。"""
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise WeComCryptoError("回调 XML 含不允许的实体声明")
    try:
        # noqa 说明：已在上面拒绝 DOCTYPE/ENTITY，且回调体限长；ET 默认不解析外部实体
        root = ET.fromstring(text)  # noqa: S314
    except ET.ParseError as exc:
        raise WeComCryptoError("回调 XML 解析失败") from exc
    return {child.tag: (child.text or "").strip() for child in root}


def crypto_from_settings(settings: Settings) -> WeComCrypto:
    return WeComCrypto(settings.wecom_token, settings.wecom_aes_key, settings.wecom_corp_id)


def decrypt_callback(
    settings: Settings, msg_signature: str, timestamp: str, nonce: str, raw_body: bytes
) -> Dict[str, str]:
    """校验签名 → 解出 Encrypt → 解密 → 返回明文 XML 的字段。"""
    if not raw_body:
        raise WeComCryptoError("回调体为空")
    if len(raw_body) > MAX_CALLBACK_BYTES:
        raise WeComCryptoError("回调体过大")
    outer = _parse_xml(raw_body.decode("utf-8", "replace"))
    encrypt = outer.get("Encrypt", "")
    if not encrypt:
        raise WeComCryptoError("回调体缺少 Encrypt")
    crypto = crypto_from_settings(settings)
    if not crypto.verify(msg_signature, timestamp, nonce, encrypt):
        raise WeComCryptoError("回调签名不匹配")
    return _parse_xml(crypto.decrypt(encrypt))


# ---------------------------------------------------------------- 会话与消息
def conversation_id(open_kfid: str, external_userid: str) -> str:
    """同一客服账号下的同一客户固定一个会话，重启/重推都不会裂成多条。"""
    digest = hashlib.sha256(f"{open_kfid}|{external_userid}".encode()).hexdigest()[:24]
    return f"conv_kf_{digest}"


def _next_conversation_id(db: Session, base: str) -> str:
    """同一客户的下一次会话：`base`、`base_1`、`base_2`…

    旧会话不删（审计要留），新会话换一个 id，因此天然不会把上一轮的
    消息带进 `recent_history()`。
    """
    if db.get(Conversation, base) is None:
        return base
    index = 1
    while db.get(Conversation, f"{base}_{index}") is not None:
        index += 1
    return f"{base}_{index}"


def _pseudo_ip(external_userid: str) -> str:
    """kf 拿不到客户真实 IP（回调来自企微服务器）；用外部 id 当"来源"维度，
    让限流的 IP 桶退化成"单客户节奏"兜底，而不是把全体客户算成一个来源。"""
    return f"wecom_kf:{external_userid}"


def _ensure_conversation(
    db: Session, conv_id: str, open_kfid: str, external_userid: str, when: datetime
) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if conv is None:
        conv = Conversation(
            id=conv_id,
            channel=CHANNEL,
            channel_user_id=external_userid,
            campaign_id=f"kf:{open_kfid}"[:64],
            status="open",
            client_ip_hash=ip_hash(_pseudo_ip(external_userid)),
            created_at=when,
        )
        db.add(conv)
        db.flush()
    conv.last_message_at = when
    return conv


def _store_message(
    db: Session,
    conv_id: str,
    direction: str,
    content: str,
    provider_msg_id: str,
    when: datetime,
) -> None:
    db.add(
        Message(
            id=new_id("msg"),
            conversation_id=conv_id,
            channel=CHANNEL,
            direction=direction,
            provider_msg_id=provider_msg_id[:128],
            content=content,
            occurred_at=when,
            created_at=when,
        )
    )


# ---------------------------------------------------------------- 拉取落库
def pull_messages(
    db: Session, client: WeComKfClient, open_kfid: str, sync_token: str, limit: int = 100
) -> int:
    """把该客服账号的新消息全部落进队列表，返回新增条数（重复拉到的跳过）。"""
    if not open_kfid or not sync_token:
        logger.warning("[kf] 回调缺少 open_kfid 或 token，跳过拉取")
        return 0

    state = db.get(WeComKfCursor, open_kfid)
    cursor = state.cursor if state is not None else ""
    stored = 0
    seen: set[str] = set()
    for _ in range(MAX_SYNC_PAGES):
        data = client.sync_msg(cursor=cursor, token=sync_token, open_kfid=open_kfid, limit=limit)
        for item in data.get("msg_list") or []:
            if not isinstance(item, dict):
                continue
            msgid = str(item.get("msgid") or "")
            if msgid in seen:
                continue
            seen.add(msgid)
            if _store_inbound(db, item):
                stored += 1
        cursor = str(data.get("next_cursor") or cursor or "")
        if not data.get("has_more"):
            break

    if state is None:
        state = WeComKfCursor(open_kfid=open_kfid, cursor=cursor, updated_at=now_cn())
        db.add(state)
    else:
        state.cursor = cursor
        state.updated_at = now_cn()
    db.commit()
    return stored


def _store_inbound(db: Session, item: Dict[str, Any]) -> bool:
    msgid = str(item.get("msgid") or "").strip()
    if not msgid:
        return False
    if db.get(WeComKfInbound, msgid) is not None:
        return False
    msgtype = str(item.get("msgtype") or "")
    content = ""
    open_kfid = str(item.get("open_kfid") or "")
    external_userid = str(item.get("external_userid") or "")
    if msgtype == "text":
        content = str((item.get("text") or {}).get("content") or "")
    elif msgtype == "event":
        # 事件消息按官方文档**不返回**顶层 open_kfid/external_userid，
        # 客户标识在 event 子对象里（enter_session 事件带这两个字段）。
        event = item.get("event") or {}
        content = str(event.get("event_type") or "")
        open_kfid = open_kfid or str(event.get("open_kfid") or "")
        external_userid = external_userid or str(event.get("external_userid") or "")
    db.add(
        WeComKfInbound(
            msgid=msgid,
            open_kfid=open_kfid,
            external_userid=external_userid,
            msgtype=msgtype,
            origin=int(item.get("origin") or ORIGIN_CUSTOMER),
            content=content,
            raw=item,
            send_time=int(item.get("send_time") or 0) or None,
            status="pending",
            created_at=now_cn(),
        )
    )
    return True


# ---------------------------------------------------------------- 处理队列
def process_pending(
    db: Session, client: WeComKfClient, limit: int = 20, model: Optional[ChatModel] = None
) -> Dict[str, int]:
    """按入队顺序处理待办；同一进程内串行，避免同一客户两条消息并发回复。"""
    stats = {"done": 0, "skipped": 0, "failed": 0}
    rows: List[WeComKfInbound] = []
    if not _process_lock.acquire(blocking=False):
        return stats
    try:
        rows = (
            db.query(WeComKfInbound)
            .filter(WeComKfInbound.status == "pending")
            .order_by(WeComKfInbound.created_at, WeComKfInbound.msgid)
            .limit(limit)
            .all()
        )
        for row in rows:
            outcome = _handle_row(db, client, row, model)
            stats[outcome] = stats.get(outcome, 0) + 1
    finally:
        _process_lock.release()
    if rows:
        logger.info(
            "[kf] 队列处理 done=%d skipped=%d failed=%d",
            stats["done"],
            stats["skipped"],
            stats["failed"],
        )
    return stats


def _mark(db: Session, row: WeComKfInbound, status: str, error: str = "") -> str:
    row.status = status
    row.error = error[:255]
    row.processed_at = now_cn()
    db.commit()
    return status


def _handle_row(
    db: Session, client: WeComKfClient, row: WeComKfInbound, model: Optional[ChatModel]
) -> str:
    when = now_cn()
    if not row.open_kfid or not row.external_userid:
        # 拿不到客服账号/客户标识就无法建会话、也无处可发；事件类消息文档不返回这两个字段
        return _mark(db, row, "skipped", "missing_ids")

    if not kf_persona(row.open_kfid):
        # 未登记的客服账号：不知道该按哪套边界说话，宁可不回（也不按"入驻"兜底），
        # 标 failed 让运维在队列里看得见——新账号接入忘了配映射会立刻暴露。
        logger.warning("[kf] 未登记的客服账号 open_kfid=%s msgid=%s", row.open_kfid, row.msgid)
        return _mark(db, row, "failed", "unknown_kfid")

    conv_id = conversation_id(row.open_kfid, row.external_userid)
    row.conversation_id = conv_id
    conv = _ensure_conversation(db, conv_id, row.open_kfid, row.external_userid, when)
    state = _current_service_state(client, row)

    if row.msgtype == "event":
        # 事件（origin=4）不是客户消息，但 enter_session 要靠它发欢迎语，
        # 所以事件判断必须在 origin 判断之前，否则欢迎语永远发不出去。
        return _handle_event(db, client, row, conv, when, state)

    if row.origin != ORIGIN_CUSTOMER:
        # 接待人员/系统回执：只留队列记录，不回复也不入会话内容
        return _mark(db, row, "skipped", "not_customer")

    if row.msgtype == "text" and ai_guard.is_close_request(row.content):
        # 客户主动结束：人工接待中（本地 handoff / state=3）也必须能结束，
        # 所以这条判断放在 handoff 与状态守卫之前。
        return _handle_close_request(db, client, row, conv, when)

    menu_choice = _menu_choice(row)
    if menu_choice:
        # 菜单点击 = 文本消息 + text.menu_id，同样必须排在 handoff/状态守卫之前：
        # 否则人工接待中的点击会被当成普通客户消息静默丢掉，客户就再也回不到 AI。
        return _handle_menu_click(db, client, row, conv, when, state, menu_choice)

    if state == SERVICE_STATE_ENDED and row.msgtype in ("text", "image", "voice", "file"):
        # 企微侧会话已结束（人工在工作台点了「结束会话」，我们没有对应事件可收）：
        # 下一条客户消息按**全新会话**处理，绝不复用旧的 handoff/上下文。
        fresh_id = _next_conversation_id(db, conv_id)
        if fresh_id != conv_id:
            logger.info("[kf] 会话已结束，按新会话处理 old=%s new=%s", conv_id, fresh_id)
            conv_id = fresh_id
            row.conversation_id = conv_id
            conv = _ensure_conversation(
                db, conv_id, row.open_kfid, row.external_userid, when
            )

    if conv.status == HANDOFF_PENDING:
        # 已请求人工、还没 trans（宽限期内，会话仍在 state=0/1）：
        # - 到期后先补 trans 再按 handoff 记账（不依赖后台线程也能收敛）；
        # - 客户明确要人工 → 立即 trans，不再等宽限；
        # - 客户直接问别的 → 视为取消转接，清掉待转接标记后由 AI 正常作答。
        if _pending_expired(conv, when):
            _safe_trans_to_human(
                client, row.external_userid, row.open_kfid, msgid=f"expire:{row.msgid}"
            )
            conv.status = "handoff"
            db.commit()
            logger.info("[kf] 转人工宽限到期，补入队 conv=%s", conv.id)
        elif row.msgtype == "text" and is_human_request(row.content):
            _transfer_pending_now(db, client, conv, row, when)
            return _mark(db, row, "done", "handoff_now")
        elif row.msgtype == "text":
            _cancel_pending_handoff(db, conv)
            logger.info("[kf] 宽限期内客户继续提问，视为取消转接 conv=%s", conv.id)
        else:
            _store_message(db, conv_id, "inbound", row.content, f"{CHANNEL}:{row.msgid}", when)
            db.commit()
            return _mark(db, row, "skipped", "handoff_pending")

    if conv.status == "handoff" or conv.status == HANDOFF_WAIT:
        _store_message(db, conv_id, "inbound", row.content, f"{CHANNEL}:{row.msgid}", when)
        db.commit()
        return _mark(db, row, "skipped", "handoff")

    if state in (SERVICE_STATE_HUMAN, SERVICE_STATE_QUEUED):
        # 状态守卫：人工接待中（3）或在待接入池排队（2）时，send_msg 会被企微
        # 以 95018 拒绝。只记账；排队的会话还要落一条 human_tasks，由人工接入。
        _record_inbound(db, conv, row, when)
        if state == SERVICE_STATE_QUEUED:
            _write_human_task(db, conv, row, "service_state_queued")
        _mark_handoff(db, conv, when)
        return _mark(db, row, "skipped", f"service_state={state}")

    if row.msgtype != "text":
        _store_message(db, conv_id, "inbound", f"[{row.msgtype}]", f"{CHANNEL}:{row.msgid}", when)
        _safe_send(client, row, NON_TEXT_REPLY)
        # 菜单必须在 trans 之前发：转完人工 state=2/3，再发就是 95018
        _start_handoff(db, client, conv, row, reason=f"kf_{row.msgtype}", write_task=True)
        return _mark(db, row, "done")
    return _handle_text(db, client, row, conv, model)


def _handle_close_request(
    db: Session, client: WeComKfClient, row: WeComKfInbound, conv: Conversation, when: datetime
) -> str:
    """客户发「结束咨询」：回一句确认 + 结束企微会话（trans 4）+ 清空上下文。"""
    _store_message(db, conv.id, "inbound", row.content, f"{CHANNEL}:{row.msgid}", when)
    db.commit()
    outcome = _safe_send(client, row, ai_guard.CLOSE_REPLY)
    _store_message(
        db, conv.id, "outbound", ai_guard.CLOSE_REPLY, f"{CHANNEL}:close:{row.msgid}", when
    )
    db.commit()
    ended = reset_conversation_to_ai(db, conv, client, reason="kf_close_keyword")
    # 会话已在人工手里时 send_msg 会被拒（95018），这不是失败：客户要的效果已经达成
    return _mark(
        db,
        row,
        "done" if outcome != SEND_FAILED else "failed",
        f"closed:{outcome}:kf_ended={ended}",
    )


def _menu_choice(row: WeComKfInbound) -> str:
    """从入站报文里取菜单点击项（没有就是空串）。

    企微把"点了哪个菜单项"放在 `text.menu_id` 里，msgtype 仍是 text；
    队列表只存了 content，所以这里回读 `raw`（同步拉回来的原始报文）。
    """
    if row.msgtype != "text" or not isinstance(row.raw, dict):
        return ""
    text = row.raw.get("text")
    if not isinstance(text, dict):
        return ""
    return str(text.get("menu_id") or "").strip()


def _handle_menu_click(
    db: Session,
    client: WeComKfClient,
    row: WeComKfInbound,
    conv: Conversation,
    when: datetime,
    state: int,
    choice: str,
) -> str:
    """客户点了转人工时那条单选项菜单：点「取消转人工」就取消转接、交还 AI。

    转人工时还没 trans（本地 `handoff_pending`，会话仍在 state=0/1），所以宽限期内点取消
    可以直接回一句确认，不需要等客户再发消息；宽限已过期才点，按到期处理（trans 进人工队列）。
    若会话已经在人工手里（state=2/3），send_msg 会被拒，只能沿用旧路径：trans(4) 结束人工会话，
    下一句由 AI 回答。点击本身不写进 `messages`：它是控制信号，不是客户的话术。
    """

    if choice != MENU_CANCEL_HANDOFF:
        return _mark(db, row, "skipped", f"menu:{choice[:24]}")

    if conv.status == HANDOFF_PENDING and _pending_expired(conv, when):
        # 提示里说的"限时取消"已经过期：按到期逻辑入队，不再按取消处理
        _safe_trans_to_human(
            client, row.external_userid, row.open_kfid, msgid=f"cancel_expired:{row.msgid}"
        )
        conv.status = "handoff"
        db.commit()
        logger.info("[kf] 取消转人工已过期，按期入队 conv=%s", conv.id)
        return _mark(db, row, "done", "menu:cancel_handoff_expired")

    if state in (SERVICE_STATE_HUMAN, SERVICE_STATE_QUEUED):
        reset_conversation_to_ai(
            db, conv, client, reason="menu_cancel_handoff", now=when, reset_context=False
        )
        logger.info("[kf] 客户点「取消转人工」交还AI（人工态，稍后由下一句触发）conv=%s", conv.id)
        return _mark(db, row, "done", "menu:cancel_handoff:human")

    # state=0/1（或查询失败）：先回一句确认，再同步本地为 AI 接管，保留上下文。
    outcome = _safe_send(client, row, CANCEL_HANDOFF_REPLY)
    if outcome == SEND_OK:
        _store_message(
            db, conv.id, "outbound", CANCEL_HANDOFF_REPLY, f"{CHANNEL}:cancel:{row.msgid}", when
        )
    _cancel_pending_handoff(db, conv)
    logger.info(
        "[kf] 客户点「取消转人工」，已取消待入队 conv=%s state=%s send=%s", conv.id, state, outcome
    )
    return _mark(
        db, row, "done" if outcome != SEND_FAILED else "failed", f"menu:cancel_handoff:{outcome}"
    )


def _handle_event(
    db: Session,
    client: WeComKfClient,
    row: WeComKfInbound,
    conv: Conversation,
    when: datetime,
    state: int,
) -> str:
    if row.content != "enter_session":
        return _mark(db, row, "skipped", f"event:{row.content}")
    if conv.status in ("handoff", HANDOFF_WAIT, HANDOFF_PENDING):
        # 人工接管中/待入队：不插话，也不把状态改回来
        return _mark(db, row, "skipped", "handoff")
    # 官方 94669：只有 0（未处理）/1（由智能助手接待）允许 send_msg。
    # 2/3/4 及状态查询失败一律跳过：不猜状态、不重试，避免反复撞 95018。
    if state not in (SERVICE_STATE_UNTREATED, SERVICE_STATE_ASSISTANT):
        return _mark(db, row, "skipped", f"service_state={state}")
    if _welcome_sent_recently(db, conv.id, when):
        # 客户反复进出同一条会话：短时间内只招呼一次，不刷屏
        return _mark(db, row, "skipped", "welcome_duplicate")
    welcome = kf_welcome(row.open_kfid, demo=get_settings().ai_mode != "live")
    invalid = _output_invalid_reason(welcome)
    if invalid:
        # 文案是配置项：校验不过就不发（发出去就是对外承诺），但标 failed 让告警看得见，
        # 同时由 tests/test_wecom_kf.py 对所有配置文案做校验，改坏了在 CI 就暴露。
        logger.error("[kf] 欢迎语未通过输出校验 reason=%s msgid=%s", invalid, row.msgid)
        return _mark(db, row, "failed", f"welcome_invalid:{invalid}")
    outcome = _safe_send(client, row, welcome)
    if outcome == SEND_SESSION_INVALID:
        return _mark(db, row, "skipped", "session_status_invalid")
    if outcome == SEND_FAILED:
        return _mark(db, row, "failed", "send_failed")
    _store_message(db, conv.id, "outbound", welcome, f"{CHANNEL}:welcome:{row.msgid}", when)
    db.commit()
    return _mark(db, row, "done")


def _output_invalid_reason(text: str, allowed: Optional[set[str]] = None) -> str:
    """固定话术与模型答案共用同一套输出校验（数字白名单/无承诺/无链接）+ 渠道校验。"""
    output = ai_guard.check_output(text, allowed or set())
    if not output.ok:
        return output.reason
    channel = ai_guard.check_channel_output(text, CHANNEL)
    return "" if channel.ok else channel.reason


def _welcome_sent_recently(db: Session, conv_id: str, now: datetime) -> bool:
    """同一会话在去重窗口内是否已经发过欢迎语；窗口 <=0 时关闭去重。"""
    window = int(get_settings().wecom_kf_welcome_dedupe_seconds or 0)
    if window <= 0:
        return False
    return (
        db.query(Message.id)
        .filter(
            Message.conversation_id == conv_id,
            Message.direction == "outbound",
            Message.provider_msg_id.like(f"{CHANNEL}:welcome:%"),
            Message.occurred_at >= now - timedelta(seconds=window),
        )
        .first()
        is not None
    )


def _handle_text(
    db: Session,
    client: WeComKfClient,
    row: WeComKfInbound,
    conv: Conversation,
    model: Optional[ChatModel],
) -> str:
    model = model or get_chat_model()
    try:
        result = answer_question(
            db,
            question=row.content,
            conversation_id=conv.id,
            campaign_id=conv.campaign_id,
            client_ip=_pseudo_ip(row.external_userid),
            model=model,
            channel=CHANNEL,
            channel_user_id=row.external_userid,
            open_kfid=row.open_kfid,
        )
    except RateLimited:
        _safe_send(client, row, RATE_LIMIT_REPLY)
        return _mark(db, row, "done", "rate_limited")
    except InvalidPayload as exc:
        _safe_send(client, row, exc.message)
        return _mark(db, row, "done", "invalid_payload")

    grace = _handoff_grace_seconds()
    announce = True
    reply = result.reply
    if grace > 0 and result.blocked_reason.startswith("handoff_keyword:"):
        # 「转人工」类命中时 answer_question 给的是固定应答（"已经帮你登记，会有同事联系你…"），
        # 与紧随其后的倒计时提示说的是同一件事：企微渠道只留倒计时那一条，菜单后面照发。
        merged = handoff_prompt(grace)
        if merged:
            reply = merged
            announce = False
            # 审计用的 outbound 记录也换成实际下发的话术，避免库里留着客户没见过的句子
            _rewrite_last_outbound(db, conv.id, merged)

    outcome = _safe_send(client, row, reply)

    if outcome == SEND_SESSION_INVALID:
        # 会话已被人工接管/排队：不发、不重试，本条按 skipped 记（不是失败）
        if result.handoff:
            _handoff(db, conv, row, reason=result.blocked_reason or result.guard_stage, write_task=False)
        return _mark(db, row, "skipped", "session_status_invalid")
    if outcome == SEND_FAILED:
        # 回复没发出去：会话与 trace 已落库，本条标记失败等人工核对，避免重复计费式重发
        return _mark(db, row, "failed", "send_failed")

    if result.handoff:
        # answer_question 只负责落 human_tasks；这里补"给客户可点的出口"并进入待入队/转人工
        _start_handoff(
            db,
            client,
            conv,
            row,
            reason=result.blocked_reason or result.guard_stage,
            announce=announce,
        )
    return _mark(db, row, "done")


def _current_service_state(client: WeComKfClient, row: WeComKfInbound) -> int:
    """查企微会话接待状态；查询失败返回 UNKNOWN，不让一次接口抖动挡住所有回复。"""
    try:
        return client.get_service_state(row.external_userid, row.open_kfid)
    except WeComKfError as exc:
        logger.warning("[kf] 查询会话状态失败 msgid=%s err=%s", row.msgid, str(exc)[:80])
        return SERVICE_STATE_UNKNOWN


def _record_inbound(db: Session, conv: Conversation, row: WeComKfInbound, when: datetime) -> None:
    content = row.content if row.msgtype in ("text", "event") else f"[{row.msgtype}]"
    _store_message(db, conv.id, "inbound", content, f"{CHANNEL}:{row.msgid}", when)
    db.commit()


def _mark_handoff(db: Session, conv: Conversation, when: datetime) -> None:
    # 客户已经明确说要人工（handoff_wait）就不要降级成 handoff：那会让短阈值重新生效
    if conv.status != HANDOFF_WAIT:
        conv.status = "handoff"
    if conv.handoff_at is None:
        conv.handoff_at = when
    db.commit()


def _write_human_task(
    db: Session, conv: Conversation, row: WeComKfInbound, reason: str
) -> None:
    now = now_cn()
    question = (
        redact_user_text(row.content, limit=200)
        if row.msgtype == "text"
        else f"[{row.msgtype}]"
    )
    db.add(
        HumanTask(
            id=new_id("task"),
            conversation_id=conv.id,
            trace_id="",
            reason=reason[:64],
            question_redacted=question,
            status="pending",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()


def _handoff(
    db: Session,
    conv: Conversation,
    row: WeComKfInbound,
    reason: str,
    write_task: Optional[bool] = None,
) -> None:
    """非文本/媒体消息进人工队列：answer_question 没跑，这里补一条任务。

    文本消息的 `human_tasks` 已由 answer_question 落库，不重复写；
    两种路径都只在这里记一条告警日志，便于按 conv 追溯。
    """
    if write_task is None:
        write_task = row.msgtype != "text"
    if write_task:
        _write_human_task(db, conv, row, reason)
    _mark_handoff(db, conv, now_cn())
    logger.warning("[kf] 转人工 conv=%s reason=%s msgtype=%s", conv.id, reason[:64], row.msgtype)


def _handoff_grace_seconds() -> int:
    return int(get_settings().wecom_kf_handoff_grace_seconds or 0)


def _pending_expired(conv: Conversation, now: datetime) -> bool:
    grace = _handoff_grace_seconds()
    if grace <= 0:
        return True
    return conv.handoff_at is not None and conv.handoff_at <= now - timedelta(seconds=grace)


def _cancel_pending_handoff(db: Session, conv: Conversation) -> None:
    """取消待入队：本地回到 AI 接待，不 trans，上下文保留（客户只是不想等，不是换话题）。"""
    conv.status = "open"
    conv.handoff_at = None
    db.commit()


def _rewrite_last_outbound(db: Session, conv_id: str, content: str) -> None:
    """把 answer_question 刚落库的那条 outbound 改成实际下发的话术。

    转人工时我们用它替换掉固定应答（客户没收到那一句），库里若保留原文，
    事后核对"客户到底看到了什么"就会得出错误结论。
    """
    row = (
        db.query(Message)
        .filter(Message.conversation_id == conv_id, Message.direction == "outbound")
        .order_by(Message.created_at.desc())
        .first()
    )
    if row is not None:
        row.content = content
        db.commit()


def _transfer_pending_now(
    db: Session, client: WeComKfClient, conv: Conversation, row: WeComKfInbound, when: datetime
) -> None:
    """宽限期内客户明确要人工：立即 trans，不再等宽限到期，并改用长阈值。"""
    _record_inbound(db, conv, row, when)
    _safe_trans_to_human(client, row.external_userid, row.open_kfid, row.msgid)
    conv.status = HANDOFF_WAIT
    conv.handoff_at = when
    db.commit()
    logger.info("[kf] 客户明确要人工，立即转接 conv=%s", conv.id)


def _start_handoff(
    db: Session,
    client: WeComKfClient,
    conv: Conversation,
    row: WeComKfInbound,
    reason: str,
    write_task: Optional[bool] = None,
    announce: bool = True,
) -> None:
    """转人工出口：回复已发 → 转人工提示 + 单选项菜单 → 宽限期内先不 trans。

    只有宽限 <=0 时才立即 trans，保持旧行为（没有宽限就没有"可取消"，不发提示与菜单）。
    `announce=False` 表示上一条回复本身就是这段倒计时提示（「转人工」命中时合并成一条），
    这里只补菜单，不再重复发一遍。
    """
    _handoff(db, conv, row, reason, write_task)
    grace = _handoff_grace_seconds()
    if grace > 0:
        if announce:
            _safe_send_handoff_prompt(client, row, grace)
        else:
            _safe_send_menu(client, row)
        if conv.handoff_at is None:
            conv.handoff_at = now_cn()
        if conv.status != HANDOFF_WAIT:
            conv.status = HANDOFF_PENDING
        db.commit()
        logger.info(
            "[kf] 转人工待入队 conv=%s grace=%ds announce=%s（客户取消或到期再 trans）",
            conv.id,
            grace,
            announce,
        )
        return
    _safe_trans_to_human(client, row.external_userid, row.open_kfid, row.msgid)
    _mark_handoff(db, conv, now_cn())


def _send_error_outcome(row: WeComKfInbound, exc: WeComKfError, action: str) -> str:
    logger.warning("[kf] %s失败 msgid=%s err=%s", action, row.msgid, str(exc)[:80])
    # 95018 = 会话状态不允许接收消息（已被人工接管/排队/已结束），不是传输故障
    return SEND_SESSION_INVALID if exc.errcode == ERRCODE_SESSION_STATUS_INVALID else SEND_FAILED


def _safe_send(client: WeComKfClient, row: WeComKfInbound, text: str) -> str:
    try:
        client.send_text(row.external_userid, row.open_kfid, text)
        return SEND_OK
    except WeComKfError as exc:
        return _send_error_outcome(row, exc, "回复发送")


def handoff_prompt(grace: int) -> str:
    """转人工提示文案：秒数按配置渲染，并过同一套输出校验；不通过返回空串（宁可不发）。"""
    text = HANDOFF_PROMPT.format(grace=grace)
    invalid = _output_invalid_reason(text, {str(grace)})
    if invalid:
        logger.error("[kf] 转人工提示未通过输出校验 reason=%s", invalid)
        return ""
    return text


def _safe_send_menu(client: WeComKfClient, row: WeComKfInbound) -> str:
    """转人工前发那条可点菜单；发不出去不影响转人工本身。"""
    try:
        client.send_menu(row.external_userid, row.open_kfid, MENU_HEAD, MENU_ITEMS)
        return SEND_OK
    except WeComKfError as exc:
        return _send_error_outcome(row, exc, "菜单发送")


def _safe_send_handoff_prompt(client: WeComKfClient, row: WeComKfInbound, grace: int) -> str:
    """转人工提示（静态秒数）+ 单选项菜单；发不出去不影响转人工本身。"""
    prompt = handoff_prompt(grace)
    if prompt:
        _safe_send(client, row, prompt)
    return _safe_send_menu(client, row)


def _safe_trans_to_human(
    client: WeComKfClient, external_userid: str, open_kfid: str, msgid: str = ""
) -> None:
    """转入人工：指定接待人则 trans(3, servicer)（target=3 时 servicer 必填），
    否则进待接入池 trans(2)。指定接待人失败（95014 未配置为客服）时回落待接入池，
    否则"转人工"只落了本地任务，会话却仍留在智能助手手里。失败只告警。"""
    settings = get_settings()
    servicer = (settings.wecom_kf_handoff_servicer or "").strip()
    if servicer:
        try:
            client.trans_service_state(
                external_userid, open_kfid, SERVICE_STATE_HUMAN, servicer
            )
            return
        except WeComKfError as exc:
            logger.warning(
                "[kf] 转指定接待人失败，回落待接入池 msgid=%s err=%s", msgid, str(exc)[:80]
            )
    try:
        client.trans_service_state(
            external_userid, open_kfid, SERVICE_STATE_QUEUED
        )
    except WeComKfError as exc:
        logger.warning("[kf] 转人工状态变更失败 msgid=%s err=%s", msgid, str(exc)[:80])


# ---------------------------------------------------------------- 待入队宽限到期
def promote_pending_handoffs(
    db: Session, client: WeComKfClient, limit: int = 20, now: Optional[datetime] = None
) -> Dict[str, int]:
    """`handoff_pending` 超过宽限期 → 真正 trans 进人工队列。

    宽限的意义是让客户来得及点「取消转人工」把会话留在 AI；到期仍未取消，
    就按原逻辑转人工（待接入池或指定接待人）。只改状态，不给客户发消息。
    """
    stats = {"promoted": 0, "skipped": 0, "failed": 0}
    grace = _handoff_grace_seconds()
    if grace <= 0:
        return stats

    now = now or now_cn()
    convs: List[Conversation] = (
        db.query(Conversation)
        .filter(
            Conversation.channel == CHANNEL,
            Conversation.status == HANDOFF_PENDING,
            Conversation.handoff_at.isnot(None),
            Conversation.handoff_at <= now - timedelta(seconds=grace),
        )
        .order_by(Conversation.handoff_at)
        .limit(limit)
        .all()
    )
    for conv in convs:
        open_kfid = (conv.campaign_id or "").removeprefix("kf:")
        external_userid = conv.channel_user_id or ""
        if not open_kfid or not external_userid:
            stats["skipped"] += 1
            continue
        _safe_trans_to_human(
            client, external_userid, open_kfid, msgid=f"promote:{conv.id}"
        )
        conv.status = "handoff"
        db.commit()
        stats["promoted"] += 1
        logger.info("[kf] 转人工宽限到期入队 conv=%s grace=%ds", conv.id, grace)
    return stats


# ---------------------------------------------------------------- 人工超时交还 AI
def _last_inbound_at(db: Session, conv_id: str) -> Optional[datetime]:
    """该会话最后一条入站（客户/接待人员）的时间，用来判断"还在说话"。"""
    return (
        db.query(func.max(WeComKfInbound.created_at))
        .filter(WeComKfInbound.conversation_id == conv_id)
        .scalar()
    )


def _servicer_replied(db: Session, conv_id: str, since: Optional[datetime]) -> bool:
    """转人工之后接待人员是否真的开过口（origin=5）。"""
    query = db.query(WeComKfInbound.msgid).filter(
        WeComKfInbound.conversation_id == conv_id,
        WeComKfInbound.origin == ORIGIN_SERVICER,
    )
    if since is not None:
        query = query.filter(WeComKfInbound.created_at >= since)
    return query.first() is not None


def reclaim_idle_handoffs(
    db: Session, client: WeComKfClient, limit: int = 20, now: Optional[datetime] = None
) -> Dict[str, int]:
    """人工接管后长时间无互动 → 结束企微会话，把会话交还 AI。

    为什么是"结束会话"而不是直接改回智能助手接待：官方 94669 的状态表里，
    3（由人工接待）只允许「转接给其他接待人员」或「结束会话」，没有 3→1 / 3→0；
    而 4（已结束）不允许 API 变更，客户下一条消息会把会话带回 0（未处理），
    AI 随即可以正常回复——这是文档允许的唯一合法路径（实测 3→1/3→2 返回 95016）。

    两条阈值（都可配，见 .env）：
    - `WECOM_KF_UNANSWERED_RECLAIM_SECONDS`（默认 900s）：转人工后**接待人员一条都没回**，
      从转人工那一刻起算，超过就交还 AI。客户在此期间发消息不会延长它——
      否则客户一句"在吗"就能把会话永久钉在没人接待的人工状态里；
    - `WECOM_KF_AI_RECLAIM_SECONDS`（默认 7200s）：接待人员已经回过话（或客户明确说要人工），
      按"最后一条互动"算，避免把还在对话的人工抢下线。
    总开关仍是 `WECOM_KF_AI_RECLAIM_SECONDS <= 0` 时整体关闭。只改状态，不给客户发消息。
    """
    stats = {"reclaimed": 0, "skipped": 0, "failed": 0}
    settings = get_settings()
    long_threshold = int(settings.wecom_kf_ai_reclaim_seconds or 0)
    if long_threshold <= 0:
        return stats
    short_threshold = int(settings.wecom_kf_unanswered_reclaim_seconds or 0)
    if short_threshold <= 0:
        short_threshold = long_threshold

    now = now or now_cn()
    convs: List[Conversation] = (
        db.query(Conversation)
        .filter(
            Conversation.channel == CHANNEL,
            Conversation.status.in_(("handoff", HANDOFF_WAIT)),
        )
        .order_by(Conversation.last_message_at)
        .limit(limit)
        .all()
    )
    for conv in convs:
        last_seen = _last_inbound_at(db, conv.id)
        answered = _servicer_replied(db, conv.id, conv.handoff_at)
        if conv.status == HANDOFF_WAIT or answered:
            # 客户明确要等人工 / 人工已经开过口：按双方最后一条互动算长阈值
            threshold = long_threshold
            idle_at = last_seen or conv.last_message_at or conv.handoff_at
        else:
            # 转完人工没人理：从转人工那一刻起算短阈值
            threshold = short_threshold
            idle_at = conv.handoff_at or last_seen or conv.last_message_at
        # 严格"超过"阈值才回转：刚好等于阈值（常见于定时扫描的整点对齐）不算
        if idle_at is None or idle_at >= now - timedelta(seconds=threshold):
            stats["skipped"] += 1
            continue

        open_kfid = (conv.campaign_id or "").removeprefix("kf:")
        external_userid = conv.channel_user_id or ""
        if not open_kfid or not external_userid:
            stats["skipped"] += 1
            continue

        # 与"手动结束/关键词结束"共用同一条路径：结束企微会话 + 本地交还 AI + 清空上下文
        if not reset_conversation_to_ai(db, conv, client, reason="idle_timeout", now=now):
            stats["failed"] += 1
            continue
        stats["reclaimed"] += 1
        logger.info(
            "[kf] 人工超时回转 conv=%s idle=%ds threshold=%ds answered=%s trans=4",
            conv.id,
            int((now - idle_at).total_seconds()),
            threshold,
            answered,
        )
    return stats


def start_reclaim_worker(interval_seconds: int = 15) -> Optional[threading.Thread]:
    """后台线程：扫人工超时回转 + 待入队宽限到期（单实例部署够用）。"""
    settings = get_settings()
    grace_on = int(settings.wecom_kf_handoff_grace_seconds or 0) > 0
    reclaim_on = settings.wecom_kf_ai_reclaim_seconds > 0
    if settings.app_env == "test":
        # 测试直接调用 reclaim/promote 函数，不启后台线程，避免和用例清表互相踩
        return None
    if not settings.wecom_kf_ready or not (grace_on or reclaim_on):
        return None

    from app.db.session import get_session_factory

    def _loop() -> None:
        client = WeComKfClient(
            settings.wecom_corp_id,
            settings.wecom_kf_secret,
            base_url=settings.wecom_kf_api_base,
        )
        while True:
            time.sleep(max(5, interval_seconds))
            db = get_session_factory()()
            try:
                stats = reclaim_idle_handoffs(db, client)
                promoted = promote_pending_handoffs(db, client)
                if any(stats.values()) or any(promoted.values()):
                    logger.info("[kf] 后台扫描 reclaim=%s promote=%s", stats, promoted)
            except Exception as exc:  # noqa: BLE001 - 后台循环不能因单次异常退出
                logger.warning("[kf] 后台扫描异常：%s", type(exc).__name__)
            finally:
                db.close()

    thread = threading.Thread(target=_loop, name="kf-reclaim", daemon=True)
    thread.start()
    logger.info(
        "[kf] 后台线程已启动 interval=%ds reclaim=%ds unanswered=%ds grace=%ds",
        interval_seconds,
        settings.wecom_kf_ai_reclaim_seconds,
        settings.wecom_kf_unanswered_reclaim_seconds,
        settings.wecom_kf_handoff_grace_seconds,
    )
    return thread

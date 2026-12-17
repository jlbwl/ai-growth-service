"""线索跟进闭环：状态机、跟进记录与列表读侧。

事实源固定在 growth：`leads.follow_status` / `leads.last_follow_time` 与
`lead_follow_logs`。promo 管理端通过内部接口读写，这样线索撤回、PII 清理与
跟进状态永远在同一侧收口，不会出现"promo 说跟进中、growth 说已撤回"。

状态机：
- 0 待跟进 → 1 跟进中：只在"提交跟进且当前仍是待跟进"时自动流转一次；
- 2 已转化 / 3 已流失：人工终态，后续跟进只追加记录、不覆盖状态；
- 撤回/删除（`lead_status=revoked` 或 `consent_revoked_at` 非空）一律不允许再跟进，
  返回明确错误码 6410（promo 会把文案透传到管理端）。
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.errors import AppError
from app.db.models import Lead, LeadFollowLog

FOLLOW_STATUS_PENDING = 0
FOLLOW_STATUS_FOLLOWING = 1
FOLLOW_STATUS_CONVERTED = 2
FOLLOW_STATUS_LOST = 3
FOLLOW_STATUSES = (
    FOLLOW_STATUS_PENDING,
    FOLLOW_STATUS_FOLLOWING,
    FOLLOW_STATUS_CONVERTED,
    FOLLOW_STATUS_LOST,
)

# 与 promo 管理端下拉口径一致；不用英文枚举，避免两侧各维护一份映射
FOLLOW_TYPES = ("电话", "微信", "其他")

CONTENT_MAX_LENGTH = 2000
OPERATOR_MAX_LENGTH = 64
FOLLOW_TYPE_MAX_LENGTH = 16
LEAD_IDS_MAX = 200

CODE_LEAD_NOT_FOUND = 6404
CODE_LEAD_REVOKED = 6410
CODE_INVALID_PAYLOAD = 6006


def new_log_id() -> str:
    return f"fwl_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def parse_datetime(value: Any, field: str = "nextFollowTime") -> Optional[datetime]:
    """解析前端传来的北京时间墙钟；空值返回 None。

    只接受不带时区的 `YYYY-MM-DD HH:mm:ss` / ISO 形式；带时区的一律换算到东八区后
    去掉 tzinfo（与全库 naive 东八区口径一致）。
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise AppError(f"{field} 格式不合法", CODE_INVALID_PAYLOAD, 400)
    raw = value.strip().replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise AppError(f"{field} 格式应为 YYYY-MM-DD HH:mm:ss", CODE_INVALID_PAYLOAD, 400) from None
    if parsed.tzinfo is not None:
        from app.core.clock import CN_TZ

        parsed = parsed.astimezone(CN_TZ).replace(tzinfo=None)
    return parsed


def _fmt(value: Optional[datetime]) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""


def get_lead(session: Session, lead_id: str) -> Lead:
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise AppError("线索不存在", CODE_LEAD_NOT_FOUND, 404)
    return lead


def is_revoked(lead: Lead) -> bool:
    return lead.consent_revoked_at is not None or lead.lead_status == "revoked"


def assert_followable(lead: Lead) -> None:
    if is_revoked(lead):
        raise AppError("该线索已撤回，不能再跟进", CODE_LEAD_REVOKED, 400)


def log_to_dict(log: LeadFollowLog) -> Dict[str, Any]:
    return {
        "id": log.id,
        "leadId": log.lead_id,
        "followType": log.follow_type,
        "content": log.content,
        "nextFollowTime": _fmt(log.next_follow_time),
        "createdBy": log.created_by,
        "createdAt": _fmt(log.created_at),
    }


def lead_state(lead: Lead) -> Dict[str, Any]:
    return {
        "leadId": lead.id,
        "followStatus": int(lead.follow_status or 0),
        "lastFollowTime": _fmt(lead.last_follow_time),
        "revoked": is_revoked(lead),
    }


def list_follow_logs(session: Session, lead: Lead) -> Dict[str, Any]:
    """按时间倒序返回跟进记录；同一秒内用 id 兜底保证顺序稳定。"""
    logs = (
        session.execute(
            select(LeadFollowLog)
            .where(LeadFollowLog.lead_id == lead.id)
            .order_by(LeadFollowLog.created_at.desc(), LeadFollowLog.id.desc())
        )
        .scalars()
        .all()
    )
    return {
        **lead_state(lead),
        "logs": [log_to_dict(log) for log in logs],
    }


def add_follow(
    session: Session,
    lead: Lead,
    *,
    follow_type: str,
    content: str,
    next_follow_time: Optional[datetime],
    operator: str,
) -> Dict[str, Any]:
    """写一条跟进记录；待跟进自动流转为跟进中，终态不覆盖。"""
    assert_followable(lead)

    follow_type = (follow_type or "").strip()
    if follow_type not in FOLLOW_TYPES:
        raise AppError("跟进方式不合法（电话 / 微信 / 其他）", CODE_INVALID_PAYLOAD, 400)

    content = (content or "").strip()
    if not content:
        raise AppError("请填写跟进内容", CODE_INVALID_PAYLOAD, 400)
    if len(content) > CONTENT_MAX_LENGTH:
        raise AppError(f"跟进内容超长（最多 {CONTENT_MAX_LENGTH} 字）", CODE_INVALID_PAYLOAD, 400)

    now = now_cn()
    log = LeadFollowLog(
        id=new_log_id(),
        lead_id=lead.id,
        follow_type=follow_type,
        content=content,
        next_follow_time=next_follow_time,
        created_by=(operator or "")[:OPERATOR_MAX_LENGTH],
        created_at=now,
    )
    session.add(log)

    lead.last_follow_time = now
    if int(lead.follow_status or 0) == FOLLOW_STATUS_PENDING:
        lead.follow_status = FOLLOW_STATUS_FOLLOWING
    session.commit()

    return {
        **lead_state(lead),
        "log": log_to_dict(log),
    }


def update_follow_status(session: Session, lead: Lead, status: int) -> Dict[str, Any]:
    """人工修改状态（含标记已转化 / 已流失）；撤回线索不允许再操作。"""
    assert_followable(lead)
    if status not in FOLLOW_STATUSES:
        raise AppError("跟进状态不合法", CODE_INVALID_PAYLOAD, 400)

    lead.follow_status = int(status)
    session.commit()
    return lead_state(lead)


def list_states(session: Session, lead_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """批量读取跟进状态（promo 列表分页后按 leadId 回填，避免 N+1 调用）。"""
    ids = [str(item) for item in lead_ids if item][:LEAD_IDS_MAX]
    if not ids:
        return []
    leads = session.execute(select(Lead).where(Lead.id.in_(ids))).scalars().all()
    return [lead_state(lead) for lead in leads]


def _scope_bounds(created_from: str, created_to: str) -> tuple[datetime, datetime]:
    """自然日闭区间 → 左闭右开（与 promo 的 createdAt 筛选同口径，北京时间墙钟）。"""
    try:
        start = datetime.strptime(f"{created_from} 00:00:00", "%Y-%m-%d %H:%M:%S")
        end_day = datetime.strptime(f"{created_to} 00:00:00", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise AppError(
            "日期格式应为 YYYY-MM-DD", CODE_INVALID_PAYLOAD, 400
        ) from None
    return start, end_day + timedelta(days=1)


def list_lead_ids_by_follow_status(
    session: Session,
    *,
    created_from: str,
    created_to: str,
    follow_status: int,
    channel: str = "",
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    """按跟进状态筛选线索 ID（promo 列表筛选走这条路，保证总数与分页正确）。

    只返回 ID 与状态，不返回手机号/哈希等个人信息；已撤回线索不计入。
    """
    if follow_status not in FOLLOW_STATUSES:
        raise AppError("跟进状态不合法", CODE_INVALID_PAYLOAD, 400)
    start, end = _scope_bounds(created_from, created_to)
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 100)

    conditions = [
        Lead.created_at >= start,
        Lead.created_at < end,
        Lead.consent_revoked_at.is_(None),
        Lead.lead_status != "revoked",
        Lead.follow_status == follow_status,
    ]
    if channel:
        conditions.append(Lead.channel == channel)

    total = session.execute(
        select(func.count(Lead.id)).where(*conditions)
    ).scalar_one()

    rows = (
        session.execute(
            select(Lead.id, Lead.follow_status, Lead.last_follow_time)
            .where(*conditions)
            .order_by(Lead.created_at.desc(), Lead.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .all()
    )
    return {
        "items": [
            {
                "leadId": row[0],
                "followStatus": int(row[1] or 0),
                "lastFollowTime": _fmt(row[2]),
            }
            for row in rows
        ],
        "total": int(total),
    }

"""知识库落库：草稿编辑、发布快照、版本号与线上读取。

与 `kb.py` 的分工：
- `kb.py` 只做**纯检索**（打分/召回/数字白名单），不关心数据来自文件还是数据库；
- 本模块负责**存储与版本**：草稿（kb_entries）→ 发布时生成不可变快照
  （kb_versions + kb_version_entries）→ 线上答疑只读最新已发布快照。

为什么"草稿"和"已发布"必须分开：
- 需求是"点发布才生效"；若编辑直接改线上数据，一次误保存就会改变对外口径，
  且进程重启后无法解释"为什么昨天讲的不是这一版"。
- 快照不可变，才能回答"某天的回答基于哪一版"——`ai_traces.kb_version` 指向的
  版本行永远能查出当时的全部条目内容。

版本号语义是 `kb-YYYY-MM-DD.N`，其中 **N 是全局发布序号**（历史所有版本的最大序号 +1）：
日期只是可读前缀，跨天跨月序号继续递增，保证新版本一定大于历史所有版本。
比较新旧请统一用 `version_key()`，不要比字符串、也不要只拆 `.` 后的数字。
初始种子取自 `app/knowledge/kb_v1.json`（含它自带的版本号），只灌一次。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import now_cn
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.models import KbEntryRecord, KbVersion, KbVersionEntry
from app.services import kb, kb_export, kb_index, kb_validation

VERSION_PREFIX = "kb-"
_VERSION_PATTERN = re.compile(r"^kb-(\d{4}-\d{2}-\d{2})\.(\d+)$")
_PUBLISHED_CACHE: Optional[Tuple[str, kb.KnowledgeBase]] = None
logger = get_logger(__name__)

def _not_found(message: str) -> AppError:
    return AppError(message, 6009, 404)


def _invalid(message: str, errors: List[str]) -> AppError:
    return AppError(message, 6006, 400, {"errors": errors})


def clear_published_cache() -> None:
    """发布成功后立刻失效本地缓存，保证「点发布即生效」。"""
    global _PUBLISHED_CACHE
    _PUBLISHED_CACHE = None


def _as_list(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _entry_dict(row: KbEntryRecord | KbVersionEntry) -> Dict[str, Any]:
    if isinstance(row, KbVersionEntry):
        entry_id = row.entry_id
        updated_at = ""
        updated_by = ""
    else:
        entry_id = row.id
        updated_at = row.updated_at.isoformat() if row.updated_at else ""
        updated_by = row.updated_by or ""
    return {
        "id": entry_id,
        "title": row.title,
        "body": row.body,
        "domains": _as_list(row.domains),
        "keywords": _as_list(row.keywords),
        "source": row.source,
        "enabled": bool(row.enabled),
        "updatedBy": updated_by,
        "updatedAt": updated_at,
    }


def _version_dict(row: KbVersion) -> Dict[str, Any]:
    return {
        "version": row.version,
        "entryCount": int(row.entry_count or 0),
        "note": row.note or "",
        "publishedBy": row.published_by or "",
        "publishedAt": row.published_at.isoformat() if row.published_at else "",
    }


def _to_kb_entry(data: Dict[str, Any]) -> kb.KbEntry:
    return kb.KbEntry(
        id=str(data["id"]),
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        domains=tuple(_as_list(data.get("domains"))),
        keywords=tuple(_as_list(data.get("keywords"))),
        source=str(data.get("source") or ""),
    )


def _content_hash(entries: Sequence[Dict[str, Any]]) -> str:
    stable = [
        {
            "id": entry["id"],
            "title": entry["title"],
            "body": entry["body"],
            "domains": sorted(entry["domains"]),
            "keywords": sorted(entry["keywords"]),
            "source": entry["source"],
            "enabled": bool(entry["enabled"]),
        }
        for entry in sorted(entries, key=lambda item: item["id"])
    ]
    raw = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 种子


def ensure_kb_seeded(db: Session) -> bool:
    """空库时把种子文件灌成「草稿 + 首个已发布版本」，幂等。

    种子版本号用文件里的 `kb-YYYY-MM-DD.N`，不额外递增：首次上线应当就是
    运维文档里核对到的那一版；之后的发布才走 `next_version()`。
    """
    seed = kb.load_seed_kb()
    if (
        db.execute(select(KbVersion.seq).where(KbVersion.version == seed.version)).first() is not None
        or db.execute(select(KbEntryRecord.id).limit(1)).first() is not None
        or db.execute(select(KbVersion.seq).limit(1)).first() is not None
    ):
        return False

    when = now_cn()
    rows: List[KbEntryRecord] = []
    for entry in seed.entries:
        rows.append(
            KbEntryRecord(
                id=entry.id,
                title=entry.title,
                body=entry.body,
                domains=list(entry.domains),
                keywords=list(entry.keywords),
                source=entry.source,
                enabled=True,
                updated_by="seed",
                created_at=when,
                updated_at=when,
            )
        )
    db.add_all(rows)
    db.flush()

    version = KbVersion(
        version=seed.version,
        entry_count=len(rows),
        note="初始种子（app/knowledge/kb_v1.json）",
        published_by="seed",
        published_at=when,
    )
    db.add(version)
    for position, row in enumerate(rows):
        db.add(
            KbVersionEntry(
                version=seed.version,
                entry_id=row.id,
                title=row.title,
                body=row.body,
                domains=list(row.domains or []),
                keywords=list(row.keywords or []),
                source=row.source,
                enabled=row.enabled,
                position=position,
            )
        )
    db.commit()
    clear_published_cache()
    return True


# ---------------------------------------------------------------- 线上读取


def latest_published(db: Session) -> Optional[KbVersion]:
    ensure_kb_seeded(db)
    return (
        db.execute(select(KbVersion).order_by(KbVersion.seq.desc()).limit(1))
        .scalars()
        .first()
    )


def latest_published_meta(db: Session) -> Optional[Dict[str, Any]]:
    latest = latest_published(db)
    return _version_dict(latest) if latest is not None else None


def load_published(db: Session) -> kb.KnowledgeBase:
    """线上答疑唯一入口：最新已发布快照（按版本号缓存，发布即失效）。"""
    global _PUBLISHED_CACHE
    latest = latest_published(db)
    if latest is None:
        # 理论上不可达（ensure_kb_seeded 已兜底）；返回空库让上层走「无召回→转人工」
        return kb.KnowledgeBase(version="kb-empty", updated_at="", entries=())

    if _PUBLISHED_CACHE is not None and _PUBLISHED_CACHE[0] == latest.version:
        return _PUBLISHED_CACHE[1]

    rows = (
        db.execute(
            select(KbVersionEntry)
            .where(KbVersionEntry.version == latest.version, KbVersionEntry.enabled.is_(True))
            .order_by(KbVersionEntry.position, KbVersionEntry.entry_id)
        )
        .scalars()
        .all()
    )
    entries = tuple(
        _to_kb_entry(
            {
                "id": row.entry_id,
                "title": row.title,
                "body": row.body,
                "domains": row.domains,
                "keywords": row.keywords,
                "source": row.source,
            }
        )
        for row in rows
    )
    built = kb.KnowledgeBase(
        version=latest.version,
        updated_at=latest.published_at.date().isoformat() if latest.published_at else "",
        entries=entries,
    )
    _PUBLISHED_CACHE = (latest.version, built)
    return built


# ---------------------------------------------------------------- 草稿读取/编辑


def list_draft_entries(db: Session) -> List[Dict[str, Any]]:
    ensure_kb_seeded(db)
    rows = db.execute(select(KbEntryRecord).order_by(KbEntryRecord.id)).scalars().all()
    return [_entry_dict(row) for row in rows]


def get_draft_entry(db: Session, entry_id: str) -> Dict[str, Any]:
    row = db.get(KbEntryRecord, entry_id)
    if row is None:
        raise _not_found(f"知识条目不存在：{entry_id}")
    return _entry_dict(row)


def is_dirty(db: Session) -> bool:
    latest = latest_published(db)
    if latest is None:
        return True
    draft = list_draft_entries(db)
    rows = (
        db.execute(select(KbVersionEntry).where(KbVersionEntry.version == latest.version))
        .scalars()
        .all()
    )
    published = [
        {
            "id": row.entry_id,
            "title": row.title,
            "body": row.body,
            "domains": _as_list(row.domains),
            "keywords": _as_list(row.keywords),
            "source": row.source,
            "enabled": bool(row.enabled),
        }
        for row in rows
    ]
    return _content_hash(draft) != _content_hash(published)


def update_draft_entry(
    db: Session, entry_id: str, payload: Dict[str, Any], operator: str
) -> Dict[str, Any]:
    """部分更新草稿；标题/正文等非法内容**整单拒绝**，不落半条脏数据。"""
    row = db.get(KbEntryRecord, entry_id)
    if row is None:
        raise _not_found(f"知识条目不存在：{entry_id}")

    title = payload["title"] if "title" in payload else row.title
    body = payload["body"] if "body" in payload else row.body
    domains = payload["domains"] if "domains" in payload else _as_list(row.domains)
    keywords = payload["keywords"] if "keywords" in payload else _as_list(row.keywords)
    source = payload["source"] if "source" in payload else row.source
    enabled = bool(payload["enabled"]) if "enabled" in payload else bool(row.enabled)

    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(source, str):
        raise _invalid("字段类型不正确", ["title/body/source 必须是字符串"])
    for label, value in (("domains", domains), ("keywords", keywords)):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise _invalid("字段类型不正确", [f"{label} 必须是字符串数组"])

    errors = kb_validation.validate_entry(
        entry_id=entry_id,
        title=title,
        body=body,
        domains=domains,
        keywords=keywords,
        source=source,
    )
    if errors:
        raise _invalid("知识条目校验未通过", errors)

    when = now_cn()
    row.title = title.strip()
    row.body = body.strip()
    row.domains = [item.strip() for item in domains]
    row.keywords = [item.strip() for item in keywords]
    row.source = source.strip()
    row.enabled = enabled
    row.updated_by = (operator or "")[:64]
    row.updated_at = when
    db.commit()
    db.refresh(row)
    return _entry_dict(row)


# ---------------------------------------------------------------- 发布与版本


def version_key(version: str) -> Tuple[str, int]:
    """版本新旧比较键：先比日期、再比全局序号；解析不了的版本视为最旧（`("", 0)`）。

    为什么不能直接比字符串：`kb-2026-1-9.x` 会排在 `kb-2026-12-17.x` 后面；
    也不能只拆 `.` 后面的数字：序号是全局递增的，单看它无法判断两个不同日期版本的新旧。
    """
    matched = _VERSION_PATTERN.match((version or "").strip())
    if not matched:
        return ("", 0)
    return (matched.group(1), int(matched.group(2)))


def next_version(db: Session) -> str:
    """生成下一个版本号：`kb-YYYY-MM-DD.N`，N 为全局发布序号（历史最大值 +1）。

    旧实现按"当天第几次发布"取号：跨天后 `kb-<今天>.1` 会比 `kb-<昨天>.5` 小，
    前端/脚本按数字比大小就会把旧版本当成新版本。现在序号跨天跨月继续递增，
    日期只作可读前缀；机器时钟回拨时仍取历史最大日期，保证大于历史所有版本。
    """
    keys = [version_key(version) for version in db.execute(select(KbVersion.version)).scalars()]
    valid = [key for key in keys if key[0]]
    latest_day = max((day for day, _ in valid), default="")
    highest = max((seq for _, seq in valid), default=0)
    day = max(now_cn().date().isoformat(), latest_day)
    return f"{VERSION_PREFIX}{day}.{highest + 1}"


def publish(db: Session, operator: str, note: str = "") -> Dict[str, Any]:
    ensure_kb_seeded(db)
    rows = db.execute(select(KbEntryRecord).order_by(KbEntryRecord.id)).scalars().all()
    drafts = [_entry_dict(row) for row in rows]
    errors = kb_validation.validate_publish(drafts)
    if errors:
        raise _invalid("知识库校验未通过，已拒绝发布", errors)

    operator = (operator or "")[:64]
    note = (note or "").strip()
    if len(note) > 255:
        raise _invalid("发布说明过长", ["发布说明最多 255 字符"])

    version = next_version(db)
    when = now_cn()
    db.add(
        KbVersion(
            version=version,
            entry_count=len(drafts),
            note=note,
            published_by=operator,
            published_at=when,
        )
    )
    for position, row in enumerate(rows):
        db.add(
            KbVersionEntry(
                version=version,
                entry_id=row.id,
                title=row.title,
                body=row.body,
                domains=list(row.domains or []),
                keywords=list(row.keywords or []),
                source=row.source,
                enabled=bool(row.enabled),
                position=position,
            )
        )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError("发布冲突，请重试", 6008, 409) from None
    clear_published_cache()

    # 向量索引：发布即重建（新版本号 → 新索引文件落 shared）。
    # 失败不回滚发布：检索层会按"未命中"降级，并在下一次查询时再次尝试重建。
    try:
        kb_index.rebuild(load_published(db))
    except Exception as exc:  # noqa: BLE001 - 索引重建失败不能影响发布结果
        logger.warning("[kb] 向量索引重建失败（发布已生效，检索将降级）：%s", type(exc).__name__)

    # 发布已生效后再导出种子文件；导出失败只记日志，绝不改变发布结果。
    try:
        exported = kb_export.export(db, version=version)
    except Exception as exc:  # noqa: BLE001 - 导出的任何异常都不能影响发布本身
        logger.warning("[kb] 发布后导出失败（发布已生效）：%s", exc)
    else:
        logger.info(
            "[kb] 已导出 %s（%d 条）→ %s",
            exported.version,
            exported.entry_count,
            " / ".join(str(path) for path in exported.written),
        )

    return {
        "version": version,
        "entryCount": len(drafts),
        "note": note,
        "publishedBy": operator,
        "publishedAt": when.isoformat(),
    }


def list_versions(db: Session, limit: int = 20) -> List[Dict[str, Any]]:
    ensure_kb_seeded(db)
    rows = (
        db.execute(select(KbVersion).order_by(KbVersion.seq.desc()).limit(max(1, min(limit, 100))))
        .scalars()
        .all()
    )
    return [_version_dict(row) for row in rows]


def get_version(db: Session, version: str) -> Dict[str, Any]:
    row = (
        db.execute(select(KbVersion).where(KbVersion.version == version)).scalars().first()
    )
    if row is None:
        raise _not_found(f"知识库版本不存在：{version}")
    entries = (
        db.execute(
            select(KbVersionEntry)
            .where(KbVersionEntry.version == version)
            .order_by(KbVersionEntry.position, KbVersionEntry.entry_id)
        )
        .scalars()
        .all()
    )
    data = _version_dict(row)
    data["entries"] = [_entry_dict(entry) for entry in entries]
    return data

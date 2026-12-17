"""知识库导出：把某个已发布快照写成与 `app/knowledge/kb_v1.json` 完全同构的文件。

定位（与 `kb_store.py` 的分工）：
- 线上答疑只读数据库里的最新已发布快照，`kb_v1.json` 只在空库时灌一次种子；
- 本模块把快照**自动导出**成种子文件，让「仓库里的文件」变成可查阅窗口，而不是手改入口。
  内容改动只能走管理端「AI 答疑知识库」编辑并发布，发布成功后自动重新导出。

两个落点（发布成功后同时写）：
1. `KB_EXPORT_DIR/kb_v1.json`（默认 `/www/wwwroot/ai-growth/shared/kb_export/kb_v1.json`）：
   shared 下的固定路径，**不写 release 目录**——release 不可变、回滚即丢；
2. `KB_EXPORT_SEED_PATH`（默认仓库内 `app/knowledge/kb_v1.json`）：可查阅窗口，
   与 1 内容逐字节一致；由脚本覆盖，不接受手改。

输出稳定性（避免无意义 diff）：
- 条目按快照 `position` 排序，字段顺序固定为 id/title/domains/keywords/body/source；
- 只导出**启用**条目（等于线上答疑实际可用的口径），条目数与 `/health` 的 `kbEntries` 一致；
- `meta.exportedAt` 取该版本的发布时间（不是本次执行时间），因此同一版本重复导出字节完全一致。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import KbVersion, KbVersionEntry
from app.services import kb

SEED_FILENAME = "kb_v1.json"
META_NOTE = (
    "自动生成，请勿手改：本文件由 scripts/export_kb.py 从知识库最新已发布快照导出，"
    "只作空库种子与内容查阅窗口。内容改动只能走 promo 管理端「AI 答疑知识库」编辑并发布，"
    "发布成功后会自动重新导出到本文件与 shared/kb_export/kb_v1.json。"
)


class KbExportError(RuntimeError):
    """导出失败（发布路径只记日志，绝不影响发布结果）。"""


@dataclass(frozen=True)
class ExportResult:
    version: str
    entry_count: int
    payload: bytes
    written: Tuple[Path, ...]


def shared_export_path(settings: Optional[Settings] = None) -> Path:
    current = settings or get_settings()
    return Path(current.kb_export_dir).expanduser() / SEED_FILENAME


def repo_seed_path(settings: Optional[Settings] = None) -> Optional[Path]:
    """仓库内「可查阅窗口」；配置为空时用 `kb.KB_PATH`。"""
    current = settings or get_settings()
    raw = (current.kb_export_seed_path or "").strip()
    return Path(raw).expanduser() if raw else kb.KB_PATH


def _version_row(db: Session, version: Optional[str]) -> KbVersion:
    if version:
        row = db.execute(select(KbVersion).where(KbVersion.version == version)).scalars().first()
        if row is None:
            raise KbExportError(f"知识库版本不存在：{version}")
        return row
    row = db.execute(select(KbVersion).order_by(KbVersion.seq.desc()).limit(1)).scalars().first()
    if row is None:
        raise KbExportError("知识库还没有已发布版本，无法导出")
    return row


def _enabled_entries(db: Session, version: str) -> List[Dict[str, Any]]:
    rows = (
        db.execute(
            select(KbVersionEntry)
            .where(KbVersionEntry.version == version, KbVersionEntry.enabled.is_(True))
            .order_by(KbVersionEntry.position, KbVersionEntry.entry_id)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": row.entry_id,
            "title": row.title or "",
            "domains": list(row.domains or []),
            "keywords": list(row.keywords or []),
            "body": row.body or "",
            "source": row.source or "",
        }
        for row in rows
    ]


def _read_base(base_path: Optional[Path]) -> Dict[str, Any]:
    """sources / policy 是编辑性元数据，不在版本快照里，沿用当前种子文件的值。"""
    candidates: List[Path] = []
    if base_path is not None:
        candidates.append(base_path)
    candidates.append(kb.KB_PATH)
    for candidate in candidates:
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            return raw
    return {}


def _exported_at(published_at: Optional[datetime]) -> str:
    if published_at is None:
        return ""
    return published_at.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def build_payload(
    db: Session,
    *,
    version: Optional[str] = None,
    base_path: Optional[Path] = None,
) -> ExportResult:
    """按快照渲染导出内容（不落盘）。"""
    row = _version_row(db, version)
    entries = _enabled_entries(db, row.version)
    base = _read_base(base_path)
    policy = base.get("policy")
    payload: Dict[str, Any] = {
        "meta": {
            "generated": True,
            "note": META_NOTE,
            "kbVersion": row.version,
            "exportedAt": _exported_at(row.published_at),
        },
        "version": row.version,
        "updatedAt": row.published_at.date().isoformat() if row.published_at else "",
        "sources": list(base.get("sources") or []),
        "policy": policy if isinstance(policy, dict) else {},
        "entries": entries,
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return ExportResult(
        version=row.version,
        entry_count=len(entries),
        payload=raw.encode("utf-8"),
        written=(),
    )


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def default_targets(settings: Optional[Settings] = None) -> List[Path]:
    current = settings or get_settings()
    targets = [shared_export_path(current)]
    seed = repo_seed_path(current)
    if seed is not None:
        targets.append(seed)
    return list(dict.fromkeys(targets))


def export(
    db: Session,
    *,
    version: Optional[str] = None,
    targets: Optional[Sequence[Path]] = None,
    write_seed: bool = True,
) -> ExportResult:
    """导出指定版本（默认最新已发布）；`targets` 为空时写 shared + 仓库种子。"""
    current = get_settings()
    destinations = list(targets) if targets is not None else default_targets(current)
    if not write_seed:
        seed = repo_seed_path(current)
        destinations = [path for path in destinations if seed is None or path != seed]

    base_path = repo_seed_path(current)
    result = build_payload(db, version=version, base_path=base_path)

    written: List[Path] = []
    errors: List[str] = []
    for path in destinations:
        try:
            _write_atomic(Path(path), result.payload)
        except OSError as exc:
            errors.append(f"{path}（{type(exc).__name__}）")
        else:
            written.append(Path(path))
    if errors:
        raise KbExportError("导出文件写入失败：" + "；".join(errors))
    return ExportResult(
        version=result.version,
        entry_count=result.entry_count,
        payload=result.payload,
        written=tuple(written),
    )

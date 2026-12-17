"""把知识库已发布快照导出成种子文件（默认最新已发布版本）。

用法：
    python -m scripts.export_kb                       # 写 shared 固定路径 + 仓库内种子
    python -m scripts.export_kb --version kb-2026-12-17.3
    python -m scripts.export_kb --no-seed             # 只写 shared，不动仓库内文件
    python -m scripts.export_kb --output /tmp/kb.json # 只写指定路径（部署/排查用）
    python -m scripts.export_kb --stdout              # 只打印内容，不落盘

- 导出内容与 `app/knowledge/kb_v1.json` 完全同构，可直接当空库种子；
- 同一版本重复导出字节一致（条目按发布位置排序、字段顺序固定、exportedAt 取发布快照时间）；
- 发布成功路径会自动调用同一套导出逻辑（见 `app/services/kb_store.publish`），
  失败只记日志、不影响发布，因此线上不需要手工跑这个脚本。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.db.session import get_session_factory
from app.services import kb_export, kb_store


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description="导出知识库已发布快照为 kb_v1.json")
    parser.add_argument("--version", default=None, help="知识库版本号，默认最新已发布")
    parser.add_argument("--output", default=None, help="只写该路径（不写 shared 与仓库种子）")
    parser.add_argument("--no-seed", action="store_true", help="只写 shared，不覆盖仓库内种子")
    parser.add_argument("--stdout", action="store_true", help="只打印导出内容，不落盘")
    args = parser.parse_args(argv)

    session = get_session_factory()()
    try:
        # 空库时先灌种子，保证首次也能导出（与启动路径同一套幂等逻辑）
        kb_store.ensure_kb_seeded(session)
        if args.stdout:
            result = kb_export.build_payload(session, version=args.version)
            sys.stdout.write(result.payload.decode("utf-8"))
            return 0

        targets = [Path(args.output)] if args.output else None
        result = kb_export.export(
            session,
            version=args.version,
            targets=targets,
            write_seed=not args.no_seed,
        )
    except Exception as exc:  # noqa: BLE001 - 脚本入口统一转成退出码 + 一行原因
        print(f"导出失败：{exc}", file=sys.stderr)
        return 1
    finally:
        session.close()

    print(
        json.dumps(
            {
                "version": result.version,
                "entryCount": result.entry_count,
                "written": [str(path) for path in result.written],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

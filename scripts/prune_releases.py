"""清理线上 release 目录，只保留最近若干个版本。

用法（线上）：
    /usr/bin/python3.11 scripts/prune_releases.py            # dry-run，只打印清单与可回收空间
    /usr/bin/python3.11 scripts/prune_releases.py --apply    # 真删

- 默认 dry-run：不做任何删除，只打印「将删除」的目录、各自大小与可回收空间；
- 少于等于 `--keep` 个 release 时什么都不做；
- 永不删除 `current` 指向的目录，也永不删除它的上一个版本（回滚位）；
- 只处理 `releases/` 下的真实目录（跳过软链、非 `<时间>_<标识>` 命名的条目），
  删除后打印 `df -h` 前后对比，并列出仍有保留的版本。

只用标准库，线上 `/usr/bin/python3.11` 可直接运行，不需要 release 里的 venv。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOT = Path("/www/wwwroot/ai-growth")
DEFAULT_KEEP = 5
DF = "/usr/bin/df"
DU = "/usr/bin/du"


def _tool(name: str) -> str:
    """优先线上固定路径，缺了再退回 PATH；本地 macOS 上没有 /usr/bin/df 也能跑。"""
    preferred = DF if name == "df" else DU
    if os.path.exists(preferred):
        return preferred
    return shutil.which(name) or name
# 线上命名：20261223_003559_cf28479（时间戳前缀 + 短 SHA 或人工标签）
RELEASE_NAME = re.compile(r"^\d{8}_\d{6}_[0-9A-Za-z._-]+$")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}T"


def _df(path: Path) -> str:
    """`df -h` 单行输出（只关心 release 所在的文件系统）。"""
    try:
        out = subprocess.run(  # noqa: S603 - 固定可执行文件与参数，无外部输入拼 shell
            [_tool("df"), "-h", str(path)], capture_output=True, text=True, check=False
        ).stdout
    except OSError as exc:  # pragma: no cover - 环境缺 df 时不影响清理
        return f"df 不可用：{exc}"
    if out.strip():
        return out.strip()
    usage = shutil.disk_usage(path)
    return f"total={_human(usage.total)} used={_human(usage.used)} free={_human(usage.free)}"


def _avail_bytes(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _release_size(path: Path) -> int:
    """目录占用（du -sk 与磁盘实际回收口径更接近，失败时退回逐文件累加）。"""
    try:
        out = subprocess.run(  # noqa: S603 - 固定可执行文件与参数，无外部输入拼 shell
            [_tool("du"), "-sk", str(path)], capture_output=True, text=True, check=False
        ).stdout
        first = out.split()
        if first:
            return int(first[0]) * 1024
    except (OSError, ValueError):
        pass
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.lstat().st_size
        except OSError:
            continue
    return total


def _release_dirs(releases: Path) -> list[Path]:
    items: list[Path] = []
    for path in releases.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        if not RELEASE_NAME.match(path.name):
            continue
        items.append(path)
    return items


def _order(dirs: list[Path]) -> list[Path]:
    """按 release 名里的时间戳倒序（最新在前）；同秒的用时目录 mtime 兜底。"""
    def key(path: Path) -> tuple[str, float]:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (path.name[:15], mtime)

    return sorted(dirs, key=key, reverse=True)


def plan(root: Path, keep: int) -> tuple[list[Path], list[Path], Path]:
    """返回 (待删除, 保留, current)。保护位不满足时直接退出，不做任何删除。"""
    releases = root / "releases"
    if not releases.is_dir():
        raise SystemExit(f"release 目录不存在：{releases}")
    releases = releases.resolve()
    current_link = root / "current"
    if not current_link.is_symlink():
        raise SystemExit(f"current 不是软链，拒绝执行：{current_link}")
    current = current_link.resolve()
    if current.parent != releases or not current.is_dir():
        raise SystemExit(f"current 指向不在 releases 内，拒绝执行：{current}")

    ordered = _order(_release_dirs(releases))
    if current not in ordered:
        raise SystemExit(f"current 指向的目录不在 release 清单里，拒绝执行：{current}")
    if len(ordered) <= keep:
        return [], ordered, current

    index = ordered.index(current)
    protected = {current}
    if index + 1 < len(ordered):
        protected.add(ordered[index + 1])  # 回滚位：current 的上一个版本
    keep_set = set(ordered[:keep]) | protected
    deleting = [path for path in ordered if path not in keep_set]
    kept = [path for path in ordered if path in keep_set]
    return deleting, kept, current


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="只保留最近 N 个 release，清理更旧的释放磁盘")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help=f"部署根目录（含 releases/ 与 current），默认 {DEFAULT_ROOT}")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                        help=f"保留最近多少个 release，默认 {DEFAULT_KEEP}")
    parser.add_argument("--apply", action="store_true", help="真删；不带此参数是 dry-run")
    args = parser.parse_args(argv)

    if args.keep < 1:
        raise SystemExit("--keep 至少为 1")

    deleting, kept, current = plan(args.root, args.keep)
    releases = args.root / "releases"

    print(f"root={args.root}  keep={args.keep}  current -> {current.name}")
    if not deleting:
        print(f"release 数量 <= {args.keep}（或待删为空），什么都不做。")
        for path in kept:
            print(f"  保留 {path.name}")
        return 0

    sizes = {path: _release_size(path) for path in deleting}
    total = sum(sizes.values())
    print(f"\n将删除 {len(deleting)} 个旧 release（共约 {_human(total)}）：")
    for path in deleting:
        print(f"  {path.name}  {_human(sizes[path])}")
    print("\n保留：")
    for path in kept:
        tag = " <- current" if path == current else ""
        print(f"  {path.name}{tag}")

    print(f"\n删除前 df -h {releases}\n{_df(releases)}")
    if not args.apply:
        print("\n[dry-run] 未删除任何文件；确认清单无误后加 --apply 执行。")
        return 0

    before = _avail_bytes(releases)
    failed: list[tuple[Path, str]] = []
    for path in deleting:
        try:
            shutil.rmtree(path)
            print(f"  已删除 {path.name}")
        except OSError as exc:
            failed.append((path, str(exc)))
            print(f"  删除失败 {path.name}: {exc}", file=sys.stderr)

    after = _avail_bytes(releases)
    print(f"\n删除后 df -h {releases}\n{_df(releases)}")
    # df 的可用空间差值才是真实回收量（du 的目录占用可能含共享硬链/预留块）
    print(f"\n可回收（du 口径）：约 {_human(total)}；实际可用空间增加：{_human(after - before)}")
    print(f"剩余 release {len(kept)} 个：")
    for path in kept:
        print(f"  {path.name}")
    if failed:
        print(f"\n{len(failed)} 个目录删除失败，请检查属主/权限后重跑。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
